"""The background sub-agents a headless session still holds, as its harness reports them.

A sub-agent started in the background is a child of the session that started it: closing the session ends it,
and its result is lost. The harness lists the work still in flight each time a turn ends and says when a
sub-agent stops. This keeps that list, so the driver holds the session open while it is not empty and tells an
admin when a session has to close anyway.

A shell command in the background holds no finished session: it may be a server that never ends. It is listed apart,
because a turn that ends without its result while one runs is a turn that waits for it.
"""

import asyncio
import hashlib
import logging
from typing import Any, cast

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import (
    HookCallback,
    HookContext,
    HookJSONOutput,
    HookMatcher,
    StopHookInput,
    SubagentStopHookInput,
)

from teatree.agents.harness import Harness
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import NotifyKind, notify_user

logger = logging.getLogger(__name__)

SUBAGENT_TASK_TYPE = "subagent"
SHELL_TASK_TYPE = "shell"


class BackgroundWork:
    """One session's running background sub-agents: id to description."""

    def __init__(self) -> None:
        self._running: dict[str, str] = {}
        self._command_runs = False
        self._reports_due = 0
        self._changed = asyncio.Event()

    @property
    def running(self) -> tuple[str, ...]:
        """What each sub-agent still in flight was started for."""
        return tuple(self._running.values())

    @property
    def command_runs(self) -> bool:
        """Whether a shell command was still running in the background when the last turn ended."""
        return self._command_runs

    @property
    def reports_due(self) -> int:
        """How many held sub-agents stopped whose report turn nobody has started to read."""
        return self._reports_due

    def take_report_due(self) -> bool:
        """Claim the read of one stopped sub-agent's report turn; ``False`` when none is owed."""
        if self._reports_due == 0:
            return False
        self._reports_due -= 1
        return True

    async def wait_change(self) -> None:
        self._changed.clear()
        await self._changed.wait()

    async def on_stop(self, input_data: StopHookInput, tool_use_id: str | None, context: HookContext) -> HookJSONOutput:
        """A turn ended: the harness's own list of what is in flight replaces ours."""
        del tool_use_id, context
        listed = input_data.get("background_tasks")
        if listed is not None:
            self._running = {
                str(task["id"]): str(task.get("description", "")) or str(task["id"])
                for task in listed
                if task.get("type") == SUBAGENT_TASK_TYPE
            }
            self._command_runs = any(task.get("type") == SHELL_TASK_TYPE for task in listed)
            self._changed.set()
        return {}

    async def on_subagent_stop(
        self, input_data: SubagentStopHookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        del tool_use_id, context
        if self._running.pop(str(input_data.get("agent_id", "")), None) is not None:
            self._reports_due += 1
            self._changed.set()
        return {}

    def armed_on(self, options: ClaudeAgentOptions) -> "BackgroundWork":
        """Add the two hooks that feed this to *options*, keeping every hook already there."""
        hooks: dict[Any, list[HookMatcher]] = dict(options.hooks or {})
        for event, callback in (("Stop", self.on_stop), ("SubagentStop", self.on_subagent_stop)):
            hooks[event] = [*hooks.get(event, []), HookMatcher(hooks=[cast("HookCallback", callback)])]
        options.hooks = hooks
        return self


def arm_background_work(options: ClaudeAgentOptions, harness: Harness) -> BackgroundWork | None:
    """A hook runtime reports the background sub-agents its session holds; any other has none to report."""
    takes_hooks = getattr(getattr(harness, "harness", harness), "capabilities", None)
    return BackgroundWork().armed_on(options) if takes_hooks is not None and takes_hooks.hooks else None


def announce_lost_background_work(task_id: int, phase: str, lost: tuple[str, ...]) -> None:
    """Tell an admin that a session closed with sub-agents still running; their results are lost with it."""
    if not lost:
        return
    named = "; ".join(lost)
    logger.warning("Task %s: the session closed with %d background sub-agent(s) running: %s", task_id, len(lost), named)
    text = (
        f"The session of task {task_id} (phase `{phase}`) closed while {len(lost)} background sub-agent(s) were "
        f"still running, so their work is lost and will not be reported: {named}. Start that work again."
    )
    try:
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=f"background-work-lost:{task_id}:{len(lost)}:{hashlib.sha256(named.encode()).hexdigest()[:12]}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    except Exception:
        logger.warning("Task %s: the loss of its background sub-agents was not announced", task_id, exc_info=True)
