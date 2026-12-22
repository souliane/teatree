"""A scripted headless run for the session guard and canary tests: the real runner drives a fake harness."""

import asyncio
import contextlib
import os
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.runner import LoopWatchdog, _build_options, _drive_with_heartbeat
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.worktree import Worktree
from teatree.ops.models import AgentRunProvenance
from teatree.utils.git_run import run_strict
from tests._merge_chain_fixtures import planned_ticket
from tests._routed_dispatch_kit import ScriptedHarness, ScriptedSession

PRIVATE_ORIGIN = "https://gitlab.com/example-group/tooling/example-factory.git"
#: A credential name the deny list reads as production (``<SYSTEM>_PROD_<NAME>``), and its stage twin it allows.
PRODUCTION_CREDENTIAL = "EXAMPLE_PROD_CONSUMER_KEY"
STAGE_CREDENTIAL = "EXAMPLE_STAGE_CONSUMER_KEY"
_GIT_CONFIG = "GIT_" + "CONFIG_"


def _isolated_git(home: Path) -> dict[str, str]:
    return {"HOME": str(home), f"{_GIT_CONFIG}GLOBAL": os.devnull, f"{_GIT_CONFIG}NOSYSTEM": "1"}


@dataclass(frozen=True)
class Call:
    name: str
    tool_input: dict[str, Any]
    result: str = "ok"


class ToolCallSession(ScriptedSession):
    def __init__(self, script: list[Call], options: Any, *, hooked: bool) -> None:
        super().__init__(())
        self._script, self._options, self._hooked = script, options, hooked
        self.ran: list[Call] = []
        self.denied: list[str] = []
        self.interrupted = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def interrupt(self) -> None:
        self.interrupted = True

    async def _denied_by_hook(self, call: Call, tool_use_id: str) -> str:
        for matcher in self._options.hooks.get("PreToolUse", []):
            if matcher.matcher in {None, call.name}:
                verdict = await matcher.hooks[0](
                    {
                        "tool_name": call.name,
                        "tool_input": call.tool_input,
                        "cwd": str(self._options.cwd or "/wt"),
                        "tool_use_id": tool_use_id,
                    },
                    tool_use_id,
                    None,
                )
                if verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                    return verdict["hookSpecificOutput"]["permissionDecisionReason"]
        return ""

    async def receive_response(self) -> AsyncIterator[Any]:
        for number, call in enumerate(self._script):
            if self.interrupted:
                return
            tool_use_id = f"tool-{number}"
            denial = await self._denied_by_hook(call, tool_use_id) if self._hooked else ""
            if denial:
                self.denied.append(denial)
            else:
                self.ran.append(call)
            yield AssistantMessage(
                content=[ToolUseBlock(id=tool_use_id, name=call.name, input=call.tool_input)], model="m"
            )
            yield UserMessage(
                content=[ToolResultBlock(tool_use_id=tool_use_id, content=denial or call.result, is_error=bool(denial))]
            )
        yield AssistantMessage(content=[TextBlock(text="done")], model="m")
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
            result="done",
        )


class ToolCallHarness(ScriptedHarness):
    def __init__(self, script: list[Call], *, hooked: bool) -> None:
        super().__init__(HarnessCapabilities(hooks=hooked), ())
        self._script, self._hooked = script, hooked
        self.session: ToolCallSession | None = None

    @contextlib.asynccontextmanager
    async def open(self, options: Any) -> AsyncIterator[ToolCallSession]:
        self.session = ToolCallSession(self._script, options, hooked=self._hooked)
        yield self.session


def guarded_task(*, branch: str = "", phase: str = "shipping") -> Task:
    ticket = planned_ticket(state=Ticket.State.WORK_STARTED, planned=True)
    # A number no test branch can start with: the shared counter reaches 12 in a long worker, and "12-..." is then own.
    ticket.issue_url = f"https://example.invalid/work_items/{556_000 + ticket.pk}"
    ticket.save()
    Worktree.objects.create(
        ticket=ticket, overlay="t3-teatree", repo_path="example-factory", branch=branch or "103-fix-quoting"
    )
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    AgentRunProvenance.objects.create(task=task, run_token="0" * 16)
    task.renew_lease = lambda **_kw: None
    return task


def ticket_checkout(parent: Path, branch: str) -> Path:
    repo = parent / "checkout"
    repo.mkdir()
    run_strict(repo=str(repo), args=["init", "-q", "-b", branch])
    run_strict(
        repo=str(repo), args=["-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "x"]
    )
    run_strict(repo=str(repo), args=["remote", "add", "origin", PRIVATE_ORIGIN])
    return repo


def drive(task: Task, harness: ToolCallHarness, *, cwd: Path | None = None) -> HarnessOutcome:
    options = _build_options(task, "ctx", phase=task.phase, skills=[])
    watchdog = LoopWatchdog(max_runtime_seconds=3600)
    with tempfile.TemporaryDirectory() as scratch, patch.dict(os.environ, _isolated_git(Path(scratch))):
        own_branch = next(iter(task.ticket.worktrees.values_list("branch", flat=True)), "main")
        options.cwd = cwd or ticket_checkout(Path(scratch), own_branch)
        return asyncio.run(_drive_with_heartbeat(task, "p", options, harness, watchdog=watchdog))


def owner_cards(task: Task) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(parked_task=task, audience=DeferredQuestion.Audience.ADMIN_QUESTION))
