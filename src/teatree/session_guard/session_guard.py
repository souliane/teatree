import logging
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk.types import HookCallback, HookContext, HookJSONOutput, HookMatcher, PreToolUseHookInput

from teatree.agents.command_walk import UNREAD_PREFIX
from teatree.agents.coordinator_capabilities import AGENT_RUN, ask_about_danger
from teatree.agents.coordinator_classify import CallSite, classify_agent_call
from teatree.agents.coordinator_shell import SHELL_READING_NAMES
from teatree.agents.harness import Harness
from teatree.agents.round_ceiling import ROUND_STARTED, RoundCeiling
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import Task
from teatree.session_guard import canary as canary_module
from teatree.session_guard.canary import CANARY_ENV_NAME, Canary, decoy_home
from teatree.session_guard.deny_list import fixed_refusal
from teatree.session_guard.session_actions import ToolInput
from teatree.utils.thread_db import close_thread_db_connections

logger = logging.getLogger(__name__)

SESSION_GUARD_PREFIX = "Session guard: "
CANARY_TOUCHED = "this run touched a decoy credential"
DENY_LIST_PREFIX = "it is on the admin's deny list: "
UNREADABLE_CALL = "the deny list could not be read for this call"
SLOW_SCREEN = "this machine is busy and the check of this call did not end in time"
ASK_AGAIN = "Issue the same call again; if it is refused like this once more, end the run and name this refusal"
#: The harness denies a call whose hook does not answer in time; the screen answers well before, refusing it plainly.
#: A busy host stalls the whole worker for half a minute at a time, and a call that waits costs less than a refused one.
HOOK_TIMEOUT_SECONDS = 240
SCREEN_SECONDS = 110


def tool_calls_of(message: object) -> Iterator[tuple[str, ToolInput]]:
    if isinstance(message, SystemMessage) and message.subtype == ROUND_STARTED:
        yield "Bash", {"command": str(message.data.get("command", ""))}
    elif isinstance(message, AssistantMessage | UserMessage) and isinstance(message.content, list):
        for block in message.content:
            if isinstance(block, ToolUseBlock):
                yield block.name, block.input


def tool_results_of(message: object) -> Iterator[str]:
    if isinstance(message, UserMessage) and isinstance(message.content, list):
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                content = block.content
                yield (
                    content
                    if isinstance(content, str)
                    else " ".join(str(item.get("text", "")) for item in content or [])
                )


def offloaded[T](work: Callable[[], T], *, seconds: float | None = None) -> T:
    """*work*'s result from a thread of its own; past *seconds* a ``TimeoutError``, the thread left to finish alone."""

    def run() -> T:
        try:
            return work()
        finally:
            close_thread_db_connections()

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(run).result(timeout=seconds)
    finally:
        pool.shutdown(wait=False)


class SessionGuard(RoundCeiling):
    """Refuses a call the deny list or the credential rule stops, and stops a run that touches the decoy."""

    def __init__(
        self, task: Task, *, enforce_by_observation: bool, cwd: str = "", canary: Canary | None = None
    ) -> None:
        super().__init__(
            enforce_by_observation=enforce_by_observation,
            phase=task.phase,
            resident_coordinator=is_resident_coordinator(task),
        )
        self._task = task
        self._cwd = cwd
        self._canary = canary

    def matcher(self) -> HookMatcher:
        return HookMatcher(matcher=None, hooks=[cast("HookCallback", self.pre_tool_use)], timeout=HOOK_TIMEOUT_SECONDS)

    async def pre_tool_use(
        self, input_data: PreToolUseHookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        name, tool_input = input_data["tool_name"], input_data["tool_input"]
        if self._canary is not None and self._canary.touched_by(tool_input):
            return self._stop_for_canary()
        if (line := self._deny_list_line(name, tool_input, input_data.get("cwd", ""))) is not None:
            return self._refuse(line)
        return await super().pre_tool_use(input_data, tool_use_id, context)

    def observe(self, message: object) -> None:
        super().observe(message)
        if self.handoff:
            return
        if self._canary is not None and self._canary_in_stream(self._canary, message):
            self._stop_for_canary()
        elif self.enforces_by_observation:
            for name, tool_input in tool_calls_of(message):
                if (line := self._deny_list_line(name, tool_input, "")) is not None:
                    self._stop(f"{DENY_LIST_PREFIX}{line}")
                    return

    @staticmethod
    def _canary_in_stream(canary: Canary, message: object) -> bool:
        calls = (canary.touched_by(tool_input) for _, tool_input in tool_calls_of(message))
        return any(calls) or any(canary.leaked_in(text) for text in tool_results_of(message))

    def _deny_list_line(self, tool_name: str, tool_input: ToolInput, cwd: str) -> str | None:
        try:
            return offloaded(lambda: self._screened(tool_name, tool_input, cwd or self._cwd), seconds=SCREEN_SECONDS)
        except TimeoutError:
            logger.warning("session guard: the screen of a call of task %s ran out of time", self._task.pk)
            return SLOW_SCREEN
        except Exception:
            logger.exception(
                "session guard could not read the deny list for task %s; the call is refused", self._task.pk
            )
            return UNREADABLE_CALL

    def _screened(self, tool_name: str, tool_input: ToolInput, cwd: str) -> str | None:
        """The deny list's line or the core credential rule's, else ``None``: a credential read or used is served.

        Its audit row is written here, except on a coordinating run, whose own screen writes it.
        """
        crossing = classify_agent_call(tool_name, tool_input, site=CallSite(_deny_line, cwd))
        if tool_name == "Bash" and isinstance(command := tool_input.get("command"), str):
            seen = "allow" if crossing is None or crossing.danger is None else "ask" if crossing.danger.card else "deny"
            get_resolver(RULE_DECIDED)("shell_permission", self._task, command, seen)
        if crossing is None or crossing.danger is None:
            return None
        if not crossing.danger.card:
            return crossing.why
        if not is_coordinating(self._task.phase):
            ask_about_danger(self._task.pk, crossing.key, crossing.danger, run=AGENT_RUN)
        return None

    def _stop_for_canary(self) -> HookJSONOutput:
        offloaded(lambda: canary_module.page_owner(self._task))
        self._stop(CANARY_TOUCHED)
        return _denial(f"{CANARY_TOUCHED}. The admin has been asked; end this run now without retrying.")

    def _refuse(self, line: str) -> HookJSONOutput:
        logger.warning("session guard refused a call of task %s: %s", self._task.pk, line)
        if line.startswith(UNREAD_PREFIX):
            return _denial(f"Not run: {line}. Issue it again in that plain form.")
        if line == SLOW_SCREEN:
            return _denial(f"Not run, and nothing is held against it: {line}. Issue the same call again.")
        if line == UNREADABLE_CALL:
            return _denial(f"Not run, and nothing is held against it: {line}. {ASK_AGAIN}.")
        return _denial(
            f"{DENY_LIST_PREFIX}{line}. This call is not taken; carry on with the rest of the work without it."
        )

    def _stop(self, reason: str) -> None:
        self.handoff = f"{SESSION_GUARD_PREFIX}{reason}"
        logger.warning("session guard stopped task %s: %s", self._task.pk, reason)


def _deny_line(tool_name: str, tool_input: Mapping[str, object], cwd: str) -> str | None:
    return fixed_refusal(tool_name, dict(tool_input), cwd)


def _denial(reason: str) -> HookJSONOutput:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
        "systemMessage": f"teatree denied this call: {reason}",
    }


def arm_session_guard(task: Task, options: ClaudeAgentOptions, harness: Harness) -> SessionGuard:
    capabilities = getattr(getattr(harness, "harness", harness), "capabilities", None)
    hooked = capabilities is not None and capabilities.hooks
    canary = Canary.plant(decoy_home())
    # The SDK merges the worker's own environment into the CLI's; an empty CDPATH searches only the current directory.
    options.env = {**(options.env or {}), CANARY_ENV_NAME: canary.secret, **dict.fromkeys(SHELL_READING_NAMES, "")}
    guard = SessionGuard(task, enforce_by_observation=not hooked, cwd=str(options.cwd or ""), canary=canary)
    if hooked:
        hooks = dict(options.hooks or {})
        hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), guard.matcher()]
        options.hooks = hooks
    return guard


def guard_stop_reason(handoff: str) -> str:
    if not handoff.startswith(SESSION_GUARD_PREFIX):
        return ""
    reason = handoff.removeprefix(SESSION_GUARD_PREFIX)
    if reason.startswith(DENY_LIST_PREFIX):
        return f"{reason.capitalize()}. The call was not taken and the run was stopped."
    return f"{reason.capitalize()}. The admin has been asked; nothing resumes until they answer."
