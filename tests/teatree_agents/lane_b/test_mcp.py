"""The teatree MCP tools a Lane B run is given are served from the worker's own process, under its own task."""

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase

from teatree.agents.lane_b.config import LaneBToolConfig
from teatree.agents.lane_b.mcp import InProcessMcpToolset, build_mcp_toolsets
from teatree.agents.lane_b.toolsets import build_lane_b_toolsets
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV, MAILBOX_SOCKET_ENV
from teatree.backends.types import Service
from teatree.core.mcp_registration import serve_flags_for_phase
from teatree.core.models import McpCallAudit, Session, Task, Ticket
from teatree.mcp.access import TOOL_ACCESS, CallerKind, caller_refusal
from teatree.mcp.in_process import InProcessTeatreeMcp, SharedServer
from teatree.mcp.server import build_server
from teatree.types import AskerLevel

if TYPE_CHECKING:
    from pydantic_ai import RunContext

_PREFIX = "mcp__teatree__"
_CTX = cast("RunContext[None]", None)
_TASK = 7


def _run[T](awaitable: Coroutine[Any, Any, T]) -> T:
    async def awaited() -> T:
        return await awaitable

    return async_to_sync(awaited)()


def _serving(*flags: str, task_id: int | None = _TASK) -> InProcessTeatreeMcp:
    return InProcessTeatreeMcp(flags, task_id)


def _names(*flags: str) -> set[str]:
    return {tool.name for tool in _run(_serving(*flags).tools())}


def _call(serving: InProcessTeatreeMcp, name: str, **arguments: object) -> object:
    return _run(serving.call(name, dict(arguments)))


@pytest.mark.serves_in_process_mcp
class TestTheTeatreeToolsServedFromTheWorker(TransactionTestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create()
        self.other_ticket = Ticket.objects.create()
        Task.objects.create(pk=_TASK, ticket=self.ticket, session=Session.objects.create(ticket=self.ticket))

    def test_an_admins_run_lists_the_servers_tools_under_the_skill_names_without_the_native_mailbox(self) -> None:
        listed = _run(InProcessMcpToolset(_serving()).get_tools(_CTX))

        assert f"{_PREFIX}ticket_get" in listed
        assert f"{_PREFIX}pr_create" in listed
        assert not any("agent_mailbox_" in name for name in listed)

    def test_a_read_only_launch_registers_only_the_writes_it_grants(self) -> None:
        everything, read_only = _names(), _names("--read-only")
        granted = _names("--read-only", "--allow-write", "pr_create")

        assert "pr_create" in everything
        assert "pr_create" not in read_only
        assert "pr_create" in granted
        assert read_only < everything

    def test_a_write_phase_run_is_neither_listed_nor_served_a_change_to_what_the_bot_put_in_slack(self) -> None:
        with patch("teatree.mcp.server._required_services", return_value=frozenset({Service.SLACK})):
            with_slack = build_server()
        coding = _serving(*serve_flags_for_phase("coding"))
        with patch.object(SharedServer, "_server", with_slack):
            admins_coordinator, listed = _names(), {tool.name for tool in _run(coding.tools())}
            for tool in ("slack_delete", "slack_edit", "slack_unreact"):
                with self.subTest(tool=tool):
                    assert tool in admins_coordinator
                    assert tool not in listed
                    refused = _call(coding, tool, channel="C1", ts="1.2")
                    assert refused == {"error": f"{tool} is not a tool this run was given."}

    def test_a_colleagues_run_is_offered_less_than_an_admins(self) -> None:
        colleague = _names("--colleague")

        assert colleague
        assert colleague < _names()
        assert "config_setting_set" not in colleague

    def test_the_caller_is_the_runs_own_task_never_the_local_session_and_never_an_admin(self) -> None:
        admin, colleague = _serving().caller(), _serving("--colleague").caller()
        admin, colleague = _run(admin), _run(colleague)

        assert (admin.key, admin.kind, admin.role) == (f"task:{_TASK}", CallerKind.RUN, AskerLevel.COLLEAGUE)
        assert (colleague.key, colleague.kind, colleague.role) == (
            f"task:{_TASK}",
            CallerKind.PERSON,
            AskerLevel.COLLEAGUE,
        )

    def test_a_run_reads_its_own_ticket_and_is_refused_another_ones(self) -> None:
        serving = _serving()

        own = _call(serving, "ticket_get", ticket=str(self.ticket.pk))
        other = _call(serving, "ticket_get", ticket=str(self.other_ticket.pk))

        assert "error" not in own
        assert other == {"error": f"ticket_get refused: ticket {self.other_ticket.pk} is not on this run."}

    def test_a_run_names_a_ticket_by_any_reference_that_resolves_to_its_own(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url="https://example.test/work_items/535")

        assert "error" not in _call(_serving(), "ticket_get", ticket="https://example.test/work_items/535")

    def test_a_colleagues_run_is_held_to_its_own_ticket_on_reads_as_well(self) -> None:
        serving = _serving("--colleague")

        assert "error" not in _call(serving, "ticket_get", ticket=str(self.ticket.pk))
        assert "is not on this run" in str(_call(serving, "ticket_get", ticket=str(self.other_ticket.pk)))

    def test_a_run_writes_on_its_own_task_and_ticket_only(self) -> None:
        caller = _run(_serving().caller())
        own_task, other_task = {"task_id": str(_TASK)}, {"task_id": str(_TASK + 1)}

        assert caller_refusal(caller, "task_fail", TOOL_ACCESS["task_fail"], own_task) == ""
        assert "is not on this run" in caller_refusal(caller, "task_fail", TOOL_ACCESS["task_fail"], other_task)
        assert caller_refusal(caller, "pr_create", TOOL_ACCESS["pr_create"], {"ticket": str(self.ticket.pk)}) == ""
        assert "is not on this run" in caller_refusal(
            caller, "pr_create", TOOL_ACCESS["pr_create"], {"ticket": str(self.other_ticket.pk)}
        )

    def test_a_run_with_no_task_has_no_caller_and_is_given_no_tool(self) -> None:
        serving = _serving(task_id=None)

        assert _run(serving.tools()) == []
        assert _call(serving, "ticket_list") == {"error": "ticket_list is not a tool this run was given."}

    def test_a_tool_the_run_was_not_listed_is_refused_by_name_the_native_mailbox_included(self) -> None:
        serving = _serving("--read-only")

        assert _call(serving, "pr_create", ticket="1") == {"error": "pr_create is not a tool this run was given."}
        assert _call(serving, "agent_mailbox_self") == {"error": "agent_mailbox_self is not a tool this run was given."}

    def test_a_listed_tool_is_served_and_a_colleagues_call_of_an_admin_tool_is_refused(self) -> None:
        assert "error" not in str(_call(_serving(), "ticket_list"))
        colleague = _serving("--colleague", "--allow-write", "config_setting_set")
        _run(colleague.tools())

        assert _call(colleague, "config_setting_set", key="agent_harness", value="claude_sdk") == {
            "error": "config_setting_set is not a tool this run was given."
        }

    def test_a_call_leaves_an_audit_row_under_the_runs_own_caller(self) -> None:
        _call(_serving(), "ticket_list")

        row = McpCallAudit.objects.get(tool="ticket_list")
        assert (row.caller_key, row.caller_source) == (f"task:{_TASK}", "run grant")

    def test_every_run_reaches_the_one_server_the_worker_built(self) -> None:
        second = Task.objects.create(
            pk=_TASK + 1, ticket=self.other_ticket, session=Session.objects.create(ticket=self.other_ticket)
        )
        runs = [_serving(), _serving("--read-only"), _serving("--colleague"), _serving(task_id=second.pk)]

        with (
            patch.object(SharedServer, "_server", None),
            patch("teatree.mcp.in_process.build_server", wraps=build_server) as built,
        ):
            for run in runs:
                _run(run.tools())

        assert built.call_count == 1
        assert {_run(run.caller()).key for run in runs} == {f"task:{_TASK}", f"task:{second.pk}"}

    def test_the_workers_own_mailbox_identity_is_never_read(self) -> None:
        identity = {MAILBOX_SOCKET_ENV: "/run/worker-mailbox.sock", MAILBOX_AUTH_ENV: "not-a-run-credential"}

        with patch.dict("os.environ", identity):
            names = _names()

        assert not any(name.startswith("agent_mailbox_") for name in names)

    def test_the_lane_mounts_exactly_one_teatree_toolset_for_a_phase(self) -> None:
        toolsets = build_lane_b_toolsets(LaneBToolConfig(phase="coding", task_id=_TASK)).toolsets

        assert [type(toolset) for toolset in toolsets].count(InProcessMcpToolset) == 1

    def test_building_the_toolset_starts_no_server_process(self) -> None:
        [toolset] = build_mcp_toolsets(serve_flags=["--read-only"], task_id=_TASK)

        assert isinstance(toolset, InProcessMcpToolset)
        assert isinstance(toolset.serving, InProcessTeatreeMcp)
