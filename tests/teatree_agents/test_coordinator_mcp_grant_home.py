# test-path: cross-cutting — every reader of a coordinating run's MCP write grant asks coordinator_capabilities.
import ast
from pathlib import Path

from django.test import TestCase

from teatree.agents.claude_coordinator_limits import CLAUDE_VOCABULARY
from teatree.agents.coordinator_capabilities import mcp_write_granted, serve_flags_for_task
from teatree.agents.coordinator_classify import classify_read_only_call
from teatree.agents.lane_b.mailbox import build_mailbox_toolset
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.core.modelkit.phase_tools import mcp_write_tools_for_phase
from teatree.core.models import Session, Task, Ticket

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_PHASE_GRANT_READERS = frozenset({"mcp_write_tools_for_phase", "mcp_write_tool_granted", "serve_flags_for_phase"})
#: Its definition, the one router, and launch fallbacks a coordinating dispatch never reaches.
_ALLOWED = frozenset(
    {
        "teatree/core/modelkit/phase_tools.py",
        "teatree/core/mcp_registration.py",
        "teatree/agents/coordinator_capabilities.py",
        "teatree/agents/_runner_options.py",
        "teatree/agents/lane_b/toolsets.py",
    }
)
_CLIENT = MailboxClient(socket_path=Path("missing.sock"), token="t")


def _task(asker_level: str) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, overlay="t3-teatree"), phase="coordinating"
    )
    task.merge_slack_origin(slack_ts="1.0", asker_level=asker_level)
    return task


def test_no_module_but_the_home_reads_a_phase_mcp_grant() -> None:
    readers = sorted(
        str(path.relative_to(_SRC.parent))
        for path in _SRC.rglob("*.py")
        if any(
            isinstance(node, ast.Name | ast.Attribute)
            and (node.id if isinstance(node, ast.Name) else node.attr) in _PHASE_GRANT_READERS
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    )

    assert set(readers) <= _ALLOWED, set(readers) - _ALLOWED


def test_the_phase_table_grants_a_coordinating_run_no_mcp_write_of_its_own() -> None:
    assert mcp_write_tools_for_phase("coordinating") == frozenset()


class TestTheAskerDecidesTheCoordinatorsWrites(TestCase):
    def test_an_admins_run_gets_the_whole_mailbox_and_escalate(self) -> None:
        task = _task("admin")

        tools = set(build_mailbox_toolset(_CLIENT, serve_flags_for_task(task)).tools)

        assert {"agent_mailbox_send", "agent_mailbox_inbox", "escalate"} <= tools
        assert mcp_write_granted(task, "escalate")
        assert mcp_write_granted(task, "gitlab_issue_create")

    def test_a_colleagues_run_reads_the_mailbox_and_writes_nothing(self) -> None:
        task = _task("colleague")

        tools = set(build_mailbox_toolset(_CLIENT, serve_flags_for_task(task)).tools)

        assert tools == {"agent_mailbox_self", "agent_mailbox_peers"}
        assert not mcp_write_granted(task, "escalate")
        assert not mcp_write_granted(task, "agent_mailbox_inbox")

    def test_a_colleagues_screen_still_refuses_the_mailbox_writes(self) -> None:
        for tool in ("agent_mailbox_send", "agent_mailbox_inbox", "escalate"):
            with self.subTest(tool=tool):
                assert classify_read_only_call(f"mcp__teatree__{tool}", {}, CLAUDE_VOCABULARY) is not None
