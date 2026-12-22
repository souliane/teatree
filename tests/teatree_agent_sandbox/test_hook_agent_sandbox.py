"""Where the sandbox is demanded each core spawn site asks the overlay's runtime hook, and runs as core does without one.

Every site is driven through the vendored entry point it belongs to. Each site reads one observable effect with the
attribute set to None on the discovery-cached overlay, and four also read it with the hook in place.
"""

import asyncio
import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from pydantic_ai.models.test import TestModel

from teatree.agent_sandbox import bridge, dispatch
from teatree.agent_sandbox.run_context import RUN_CONTEXT_SETTING, run_context_file
from teatree.agents._runner_options import _wire_teatree_mcp_server
from teatree.agents.claude_cli_spawn import prepared_spawn
from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.harness_registry import HarnessFallbackError
from teatree.agents.phase_handoff import delivered_phase_handoff
from teatree.agents.runner_preparation import _admission_park_or_child_env
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import hooks_verdict
from teatree.core.intake.resolve import WorktreeNotFoundError, resolve_worktree
from teatree.core.mcp_registration import EXPECTED_COMMAND, TEATREE_MCP_SERVER_NAME
from teatree.core.models import Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.overlay_loader import get_all_overlays
from teatree.deploy_layout import LAUNCHER_DIRECTORY
from teatree.eval.api_runner import CleanRoomConfig, build_sdk_options
from teatree.loops.worker import WorkerSeams
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.git_forge import ForgeGit
from tests._control_plane import CONTROL_PLANE

pytestmark = pytest.mark.django_db

LAUNCHER_DIR = LAUNCHER_DIRECTORY


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    environment = {
        **CONTROL_PLANE,
        "FACTORY_SRC_DIR": str(tmp_path / "src"),
        dispatch.RUNS_DIR_SETTING: str(tmp_path / "runs"),
        "FACTORY_AGENT_RUN_SOCKETS_DIR": str(tmp_path / "no-run-sockets"),
        bridge.BRIDGE_DIR_SETTING: str(tmp_path / "bridge"),
        "FACTORY_PUSH_GATES_DIR": str(tmp_path / "no-gates"),
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(dispatch, "IDLE_POLL_SECONDS", 0.01)
    bridge.stop_serving()
    yield tmp_path
    bridge.stop_serving()
    subprocess.run(["chmod", "-R", "u+rwx", str(tmp_path)], check=True)


def _hooked() -> None:
    assert get_all_overlays()[FACTORY_OVERLAY].agent_sandbox is not None


def _plain() -> AbstractContextManager[object]:
    return patch.object(get_all_overlays()[FACTORY_OVERLAY], "agent_sandbox", None)


def _launcher(world: Path, name: str) -> str:
    return str(world / "src" / LAUNCHER_DIR / name)


def _spawned_cli(_world: Path) -> str | None:
    with prepared_spawn(ClaudeAgentOptions()) as spawned:
        return None if spawned.cli_path is None else Path(spawned.cli_path).name


def _bridged_mcp_command(_world: Path) -> str:
    options = ClaudeAgentOptions()
    with dispatch.RunScope("token", Path("context.json")).entered():
        _wire_teatree_mcp_server(options, phase="coding")
    return Path(cast("dict[str, Any]", options.mcp_servers)[TEATREE_MCP_SERVER_NAME]["command"]).name


def _handoff_store_beside_the_slot(world: Path) -> bool:
    ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url="https://example.test/work_items/1")
    parent = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="planning")
    TaskAttempt.objects.create(task=parent, exit_code=0, result={"summary": "planned"})
    child = Task.objects.create(ticket=ticket, session=parent.session, phase="coding", parent_task=parent)
    with delivered_phase_handoff(child) as handoff:
        assert handoff is not None
        return handoff.is_relative_to(world / "runs" / "handoff")


def _parked_for_want_of_a_slot(_world: Path) -> bool:
    ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    with patch("teatree.agents.runner_preparation._resolve_child_env_or_failure", return_value="resolved"):
        return _admission_park_or_child_env(task, ClaudeSdkHarness(), None) != "resolved"


def _worktree_from_the_runs_snapshot(world: Path) -> bool:
    ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url="https://example.test/work_items/2")
    checkout = world / "checkout"
    checkout.mkdir()
    Worktree.objects.create(
        ticket=ticket,
        overlay=FACTORY_OVERLAY,
        repo_path="checkout",
        branch="b",
        db_name="wt2",
        extra={"worktree_path": str(checkout)},
    )
    with run_context_file(world / "context", ticket) as snapshot:
        Worktree.objects.all().delete()
        with patch.dict(os.environ, {RUN_CONTEXT_SETTING: str(snapshot)}):
            try:
                return resolve_worktree(str(checkout)).branch == "b"
            except WorktreeNotFoundError:
                return False


def _lane_b_dispatch_refused(_world: Path) -> bool:
    async def open_it() -> None:
        async with PydanticAiHarness(model=TestModel(), phase="coding").open(ClaudeAgentOptions()):
            pass

    try:
        asyncio.run(open_it())
    except HarnessFallbackError:
        return True
    return False


def _eval_harness_refused(world: Path) -> bool:
    config = CleanRoomConfig(
        system_prompt="s", workspace=world, cwd=str(world), env={}, allowed_tools=(), model="m", max_turns=1
    )
    try:
        build_sdk_options(config)
    except dispatch.SandboxRefusalError:
        return True
    return False


def _push_refused_by_the_sandbox_verdict(world: Path) -> bool:
    verdict = hooks_verdict(ForgeGit(str(world)), resolved_branch=BranchRef("feature"), gates_waived=False)
    return bool(verdict.failure)


def _bridge_served_at_worker_start(world: Path) -> bool:
    with patch("teatree.agents.live_orchestrator.start_shared_orchestrator_peer"):
        WorkerSeams().start_live_ingress()
    return (world / "bridge" / bridge.SOCKET_NAME).exists()


SITES: dict[str, tuple[Callable[[Path], object], object]] = {
    "spawned_cli": (_spawned_cli, None),
    "bridged_mcp_command": (_bridged_mcp_command, Path(EXPECTED_COMMAND).name),
    "handoff_store_beside_the_slot": (_handoff_store_beside_the_slot, False),
    "parked_for_want_of_a_slot": (_parked_for_want_of_a_slot, False),
    "worktree_from_the_runs_snapshot": (_worktree_from_the_runs_snapshot, False),
    "lane_b_dispatch_refused": (_lane_b_dispatch_refused, False),
    "eval_harness_refused": (_eval_harness_refused, False),
    "push_refused_by_the_sandbox_verdict": (_push_refused_by_the_sandbox_verdict, False),
    "bridge_served_at_worker_start": (_bridge_served_at_worker_start, False),
}

# The hooked answer of every other site is pinned by test_agent_sandbox_patches.py.
HOOKED_ANSWERS = {
    "worktree_from_the_runs_snapshot": True,
    "push_refused_by_the_sandbox_verdict": True,
}


class TestHookAgentSandbox:
    @pytest.mark.parametrize("site", HOOKED_ANSWERS)
    def test_the_overlays_hook_answers_where_the_sandbox_is_demanded(self, site: str, world: Path) -> None:
        observe, _plain_answer = SITES[site]
        _hooked()

        assert observe(world) == HOOKED_ANSWERS[site]

    @pytest.mark.parametrize("site", SITES)
    def test_without_the_hook_the_site_runs_as_core_does(self, site: str, world: Path) -> None:
        observe, plain = SITES[site]

        with _plain():
            assert observe(world) == plain
