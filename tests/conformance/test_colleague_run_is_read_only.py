"""A coordinating run for an asker who is not an admin is refused every write tool, and one module says so."""

import ast
import asyncio
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.claude_coordinator_limits import CoordinatorLimits
from teatree.backends.types import Service
from teatree.core.modelkit.phase_tools import PEER_WRITES
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import Session, Task, Ticket
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp.server import build_server
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests.conformance._src_tree import SRC_DIR, parsed_modules

if TYPE_CHECKING:
    from claude_agent_sdk.types import PreToolUseHookInput

_BUILT_IN_WRITES: dict[str, dict[str, object]] = {
    "Write": {"file_path": "/tmp/notes.txt", "content": "x"},
    "Edit": {"file_path": "/tmp/notes.txt", "old_string": "a", "new_string": "b"},
    "MultiEdit": {"file_path": "/tmp/notes.txt", "edits": []},
    "NotebookEdit": {"notebook_path": "/tmp/n.ipynb", "new_source": "x"},
}
_MCP_PREFIXES = ("mcp__teatree__", "mcp__plugin_t3_teatree__")
_NOT_ADMIN_ORIGINS: dict[str, dict[str, str]] = {
    "colleague": {"asker_level": "colleague"},
    "unrecognised": {"asker_level": "owner"},
    "none recorded": {},
}


class _GitLabOverlay(StubOverlay):
    def __init__(self) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset({Service.GITLAB}))
        bind_hooks(self, ConnectorHooks())


def _served_gitlab_issue_writes() -> frozenset[str]:
    with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _GitLabOverlay()}):
        tools = asyncio.run(build_server().list_tools())
    return frozenset(
        tool.name
        for tool in tools
        if tool.name.startswith("gitlab_issue_") and not (tool.annotations and tool.annotations.read_only_hint)
    )


def _limits_of_a_run(origin: dict[str, str]) -> CoordinatorLimits:
    ticket = Ticket.objects.create()
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket), phase=COORDINATING_PHASE, slack_origin=origin
    )
    hooks = _build_options(task, "ctx", phase=COORDINATING_PHASE, skills=[]).hooks
    assert hooks is not None
    return hooks["PreToolUse"][0].hooks[0].__self__


def _denied(limits: CoordinatorLimits, tool_name: str, tool_input: dict[str, object]) -> bool:
    payload = cast("PreToolUseHookInput", {"tool_name": tool_name, "tool_input": tool_input})
    verdict = cast("dict[str, Any]", asyncio.run(limits.pre_tool_use(payload, None, {"signal": None})))
    return verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class TestARunForSomeoneWhoIsNotAnAdminWritesNothing(TestCase):
    def test_every_peer_and_issue_write_tool_is_refused(self) -> None:
        granted = PEER_WRITES
        issue_writes = _served_gitlab_issue_writes()
        assert "agent_mailbox_send" in granted, sorted(granted)
        assert {"gitlab_issue_note", "gitlab_issue_labels"} <= issue_writes, sorted(issue_writes)
        writes = {
            **_BUILT_IN_WRITES,
            **{f"{prefix}{tool}": {} for prefix in _MCP_PREFIXES for tool in granted | issue_writes},
        }

        for label, origin in _NOT_ADMIN_ORIGINS.items():
            limits = _limits_of_a_run(origin)
            allowed = sorted(tool for tool, tool_input in writes.items() if not _denied(limits, tool, tool_input))
            with self.subTest(asker_level=label):
                assert allowed == []

    def test_an_admin_run_keeps_a_write_tool_so_the_refusal_is_the_levels(self) -> None:
        limits = _limits_of_a_run({"asker_level": "admin"})

        assert not _denied(limits, "Write", _BUILT_IN_WRITES["Write"])


AGENTS_DIR = SRC_DIR / "agents"
COLLEAGUE_HOME = AGENTS_DIR / "colleague_run.py"
LEVEL_READS = frozenset({"asker_is_admin", "COLLEAGUE"})


def _reads_the_asker_level(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in LEVEL_READS
    if isinstance(node, ast.Attribute):
        return node.attr in LEVEL_READS
    return isinstance(node, ast.alias) and node.name in LEVEL_READS


ANSWERING_DIR = SRC_DIR / "core" / "answering"


def _reads_the_colleague_level(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "COLLEAGUE"
    if isinstance(node, ast.Attribute):
        return node.attr == "COLLEAGUE"
    return isinstance(node, ast.alias) and node.name == "COLLEAGUE"


class TestWhatAColleaguesRunHasLivesInOneModule:
    def test_no_answering_module_reads_the_colleague_level_itself(self) -> None:
        readers = sorted(
            f"{path.relative_to(SRC_DIR)}:{node.lineno}"
            for path, tree in parsed_modules(ANSWERING_DIR)
            for node in ast.walk(tree)
            if _reads_the_colleague_level(node)
        )

        assert readers == []

    def test_no_agents_module_but_the_colleague_run_reads_the_asker_level(self) -> None:
        readers = sorted(
            f"{path.relative_to(SRC_DIR)}:{node.lineno}"
            for path, tree in parsed_modules(AGENTS_DIR)
            if path != COLLEAGUE_HOME
            for node in ast.walk(tree)
            if _reads_the_asker_level(node)
        )

        assert readers == []

    def test_the_colleague_run_is_where_the_level_is_read(self) -> None:
        tree = next(tree for path, tree in parsed_modules(AGENTS_DIR) if path == COLLEAGUE_HOME)

        assert any(_reads_the_asker_level(node) for node in ast.walk(tree))


ADMIN_SEAT_READS = (
    "t3 teatree forge_read projects/10002/issues/822 --why 'read the spec'",
    "t3 teatree ticket context show 42",
    "t3 teatree ticket show 42",
    "t3 teatree tasks list",
    "t3 teatree health show",
)


class TestTheAdminsSeatIsServedEveryReadVerb(TestCase):
    def test_no_read_verb_is_refused_on_an_admins_run(self) -> None:
        limits = CoordinatorLimits()
        refused = [command for command in ADMIN_SEAT_READS if _denied(limits, "Bash", {"command": command})]

        assert refused == []
