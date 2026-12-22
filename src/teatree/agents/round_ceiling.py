"""A phase task stops at its next round boundary after its phase's work ceiling or three pushed rounds.

The wall-clock ceiling is eight hours for every phase except coordinating, which has none: a coordinator lives as
long as its conversation. A task that has not yet completed a push is never refused for age, except a shipping task,
which is the push loop.

A shipping task can repeat fix / verify-gates / push / red-pipeline rounds against a moving main
and renew its lease each time, so a deploy drain could never finish. The wall-clock
watchdog interrupts mid-work and records a failure; this acts only when a NEW round starts —
a push or ``verify-gates`` — and queues a bounded continuation of the same task.

The resident coordinator is never stopped by either bound, and the time a session spends idle is left out of the
wall clock when its idle policy leaves it out of the runtime ceiling.

A runtime that takes hooks gets :meth:`RoundCeiling.pre_tool_use`, which refuses the round
start before it runs and tells the agent to hand off. A runtime without hooks is watched
through its message stream (:meth:`RoundCeiling.observe`) and the driver interrupts it the
moment a round starts past the ceiling, then records the hand-off itself. A push counts as a
round once it has run without error.
"""

import logging
import time
from collections.abc import Callable
from pathlib import PurePath
from typing import cast

from claude_agent_sdk import AssistantMessage, SystemMessage, ToolResultBlock, ToolUseBlock, UserMessage
from claude_agent_sdk.types import HookCallback, HookContext, HookJSONOutput, HookMatcher, PreToolUseHookInput

from teatree.agents.heredoc_text import parsed_simple_commands
from teatree.agents.shell_wrapper import program_argv, wrapper_script
from teatree.core.modelkit.phases import is_coordinating
from teatree.hooks._shell_lexer import ShellWordError

logger = logging.getLogger(__name__)

WORK_CEILING_SECONDS = 8 * 60 * 60
SHIPPING_PHASE = "shipping"
PUSHED_ROUND_CEILING = 3
ROUND_TOOL_MATCHER = "Bash"
#: The ``SystemMessage`` subtype a hookless harness emits when a shell command STARTS, before
#: its completed tool block arrives; ``data["command"]`` is the command line.
ROUND_STARTED = "command_started"
TOOL_STARTED = "tool_started"

_GIT_OPTIONS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
_FLAGS_OF_A_COMMAND_THAT_RUNS_NO_ROUND = frozenset({"--help", "-h", "--dry-run"})


def work_ceiling_minutes(phase: str) -> float | None:
    """Minutes a task of *phase* may work before a new round is refused; ``None`` for the coordinating phase."""
    return None if is_coordinating(phase) else WORK_CEILING_SECONDS / 60


def _git_subcommand(argv: list[str]) -> str:
    rest = list(argv[1:])
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option in _GIT_OPTIONS_WITH_VALUE and rest:
            rest.pop(0)
    return rest[0] if rest else ""


def _t3_words(argv: list[str]) -> list[str]:
    words = []
    for token in argv[1:]:
        if token.startswith("-"):
            break
        words.append(token)
    return words


def _argv_steps(argv: list[str]) -> set[str]:
    if (script := wrapper_script(argv)) is not None:
        return _steps(script)
    program = program_argv(argv)
    if not program or _FLAGS_OF_A_COMMAND_THAT_RUNS_NO_ROUND.intersection(program[1:]):
        return set()
    name = PurePath(program[0]).name
    if name == "git":
        return {"push"} if _git_subcommand(program) == "push" else set()
    if name == "t3":
        return {"push", "verify-gates"} & set(_t3_words(program))
    return set()


def _steps(command: str) -> set[str]:
    return set().union(*(_argv_steps(argv) for argv in parsed_simple_commands(command)))


def starts_a_round(command: str) -> bool:
    """Whether *command* pushes or runs ``verify-gates`` — the steps a new round starts with."""
    try:
        return bool(_steps(command))
    except ShellWordError:
        return False


def is_a_push(command: str) -> bool:
    try:
        return "push" in _steps(command)
    except ShellWordError:
        return False


class RoundCeiling:
    """One dispatch's work clock and pushed-round count."""

    def __init__(
        self,
        *,
        enforce_by_observation: bool,
        phase: str = "",
        clock: Callable[[], float] = time.monotonic,
        resident_coordinator: bool = False,
    ) -> None:
        self._clock = clock
        self._phase = phase
        self._resident_coordinator = resident_coordinator
        self._started_at = clock()
        self._idle_seconds = 0.0
        self._idle_since: float | None = None
        self._enforce_by_observation = enforce_by_observation
        self._pending_pushes: set[str] = set()
        self.pushes = 0
        self.refused = 0
        self.handoff = ""

    async def pre_tool_use(
        self,
        input_data: PreToolUseHookInput,
        tool_use_id: str | None,
        context: HookContext,
    ) -> HookJSONOutput:
        del tool_use_id, context
        if input_data["tool_name"] != ROUND_TOOL_MATCHER:
            return {}
        try:
            steps = _steps(str(input_data["tool_input"].get("command", "")))
        except ShellWordError as exc:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"Unreadable shell command: {exc}",
                },
            }
        if not steps:
            return {}
        if breach := self._breach():
            self.refused += 1
            self.handoff = f"{breach}; refused at the start of round {self.pushes + 1}"
            return self._refusal(breach)
        return {}

    @property
    def enforces_by_observation(self) -> bool:
        return self._enforce_by_observation

    def matcher(self) -> HookMatcher:
        return HookMatcher(matcher=ROUND_TOOL_MATCHER, hooks=[cast("HookCallback", self.pre_tool_use)])

    def idle_observed(self, *, idle: bool) -> None:
        now = self._clock()
        if idle and self._idle_since is None:
            self._idle_since = now
        elif not idle and self._idle_since is not None:
            self._idle_seconds += now - self._idle_since
            self._idle_since = None

    def _worked_seconds(self) -> float:
        now = self._clock()
        idle_now = 0.0 if self._idle_since is None else now - self._idle_since
        return now - self._started_at - self._idle_seconds - idle_now

    def observe(self, message: object) -> None:
        """Count completed pushes and, on a runtime without hooks, ask for the hand-off as a round starts."""
        if isinstance(message, SystemMessage) and message.subtype == ROUND_STARTED:
            self._round_may_start(str(message.data.get("command", "")))
            return
        if not isinstance(message, AssistantMessage | UserMessage) or not isinstance(message.content, list):
            return
        for block in message.content:
            if isinstance(block, ToolUseBlock) and block.name == ROUND_TOOL_MATCHER:
                command = str(block.input.get("command", ""))
                self._round_may_start(command)
                if is_a_push(command):
                    self._pending_pushes.add(block.id)
            elif isinstance(block, ToolResultBlock) and block.tool_use_id in self._pending_pushes:
                self._pending_pushes.discard(block.tool_use_id)
                if not block.is_error:
                    self.pushes += 1

    def _round_may_start(self, command: str) -> None:
        if self._enforce_by_observation and not self.handoff and starts_a_round(command):
            breach = self._breach()
            if breach:
                self.handoff = f"{breach}; interrupted at the start of round {self.pushes + 1}"
                logger.warning("round ceiling stopped a runtime without hooks: %s", self.handoff)

    def _breach(self) -> str:
        if self._resident_coordinator:
            return ""
        worked = self._worked_seconds()
        ceiling = work_ceiling_minutes(self._phase)
        # A task that never pushed keeps its first push; a shipping task is the push loop and has none to keep.
        first_push_protected = self._phase not in {"", SHIPPING_PHASE} and self.pushes == 0
        if ceiling is not None and not first_push_protected and worked >= ceiling * 60:
            name = f"{self._phase} " if self._phase else ""
            return f"this task has worked {worked / 60:.0f} minutes (the {name}ceiling is {ceiling:g} minutes)"
        if self.pushes >= PUSHED_ROUND_CEILING:
            return f"this task has already pushed {self.pushes} rounds (ceiling {PUSHED_ROUND_CEILING} rounds)"
        return ""

    def _refusal(self, breach: str) -> HookJSONOutput:
        reason = (
            f"Round ceiling reached: {breach}. Do not start another round. The factory is stopping this run "
            "and will queue a bounded continuation to check the branch and pipeline, or record an exhausted halt."
        )
        logger.warning("round ceiling refused a new round: %s (refused=%d)", breach, self.refused)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
            "systemMessage": f"teatree stopped this task at a round boundary: {breach}.",
        }
