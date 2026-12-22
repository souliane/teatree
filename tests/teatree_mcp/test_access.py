"""Who may call which MCP tool, driven through the server's own ``call_tool``.

Admins and factory runs keep today's surface unchanged; a registered colleague keeps the reads and is refused
the admin tools before any tool body runs; an unknown caller gets nothing.
"""

import asyncio
import contextvars
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.types import Service
from teatree.core.models import ConfigSetting, DeferredQuestion, OperatorIdentity, Task
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.deployment_mode import MODE_SETTING
from teatree.mcp import access
from teatree.mcp.access import (
    LOCAL_ADMIN,
    LOCAL_COLLEAGUE,
    TOOL_ACCESS,
    Caller,
    CallerKind,
    ToolClass,
    acting_as,
    current_caller,
    role_of,
)
from teatree.mcp.server import build_server
from teatree.types import AskerLevel
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory
from tests.teatree_mcp._call_tool_result import payloads

if TYPE_CHECKING:
    from mcp.server.context import ServerRequestContext

_COLLEAGUE = Caller("gitlab:colleague", AskerLevel.COLLEAGUE, CallerKind.PERSON, "test")
_STRANGER = Caller("gitlab:stranger", AskerLevel.UNKNOWN, CallerKind.PERSON, "test")
_RUN = Caller("task:7", AskerLevel.UNKNOWN, CallerKind.RUN, "slot")
_ADMIN = Caller("gitlab:admin", AskerLevel.ADMIN, CallerKind.PERSON, "test")
_NO_REQUEST = SimpleNamespace(request=None)
_MAILBOX_ENV = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}


class _EveryService(StubOverlay):
    def __init__(self, connectors: ConnectorHooks | None = None) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset(Service))
        bind_hooks(self, connectors or ConnectorHooks())


def _full_server() -> MCPServer:
    with (
        patch.dict("os.environ", _MAILBOX_ENV),
        patch("teatree.mcp.server.get_all_overlays", return_value={"a": _EveryService()}),
    ):
        return build_server()


def _of_class(tool_class: ToolClass) -> list[str]:
    return sorted(name for name, access in TOOL_ACCESS.items() if access.tool_class is tool_class)


def _listed(server: MCPServer, caller: Caller) -> set[str]:
    with acting_as(caller):
        listed = asyncio.run(server._handle_list_tools(cast("ServerRequestContext[Any]", _NO_REQUEST), None))
    return {tool.name for tool in listed.tools}


def _refusal(server: MCPServer, caller: Caller, tool: str) -> str:
    with acting_as(caller), pytest.raises(ToolError) as refused:
        async_to_sync(server.call_tool)(tool, {})
    return str(refused.value)


class TestAdminsAndRunsKeepTodaysSurface(TestCase):
    def test_an_admin_and_a_run_list_the_unfiltered_surface(self) -> None:
        server = _full_server()
        unfiltered = {tool.name for tool in asyncio.run(MCPServer.list_tools(server))}

        for caller in (LOCAL_ADMIN, _ADMIN, _RUN):
            with self.subTest(caller=caller.key):
                assert _listed(server, caller) == unfiltered

    def test_an_admin_and_a_run_reach_an_admin_only_tool_body(self) -> None:
        server = _full_server()

        for caller in (LOCAL_ADMIN, _ADMIN, _RUN):
            with self.subTest(caller=caller.key), acting_as(caller):
                assert payloads(async_to_sync(server.call_tool)("question_list", {})) == []


class TestAColleague(TestCase):
    def test_lists_only_the_reads_and_the_writes_on_their_own_tickets(self) -> None:
        server = _full_server()
        registered = {tool.name for tool in asyncio.run(MCPServer.list_tools(server))}
        listed = _listed(server, _COLLEAGUE)

        assert listed == registered & {
            *_of_class(ToolClass.READ_ANY),
            *_of_class(ToolClass.OWN_SCOPE),
            *_of_class(ToolClass.OWN_MESSAGE),
        }
        assert "pr_create" in listed
        assert listed.isdisjoint({"pr_merge", "question_list", "slack_mentions", "notion_page_status"})

    def test_is_refused_pr_merge_as_admin_only(self) -> None:
        assert _refusal(_full_server(), _COLLEAGUE, "pr_merge") == "pr_merge refused: only an admin may use it."

    def test_is_refused_every_admin_only_tool_in_plain_words(self) -> None:
        server = _full_server()

        for tool in _of_class(ToolClass.ADMIN_ONLY):
            with self.subTest(tool=tool):
                assert _refusal(server, _COLLEAGUE, tool) == f"{tool} refused: only an admin may use it."

    def test_refusal_comes_before_the_tool_body(self) -> None:
        server = _full_server()
        cases = (
            ("task_create", {"ticket": 1, "phase": "coding", "reason": "go"}),
            ("record_e2e_run", {"ticket": "1"}),
        )

        for name, arguments in cases:
            with (
                self.subTest(tool=name),
                patch("teatree.mcp.write_tools.run_command") as run_command,
                acting_as(_COLLEAGUE),
                pytest.raises(ToolError, match="only an admin"),
            ):
                async_to_sync(server.call_tool)(name, arguments)

            run_command.assert_not_called()

    def test_reads_any_ticket(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", short_description="visible to everyone")
        server = _full_server()

        with acting_as(_COLLEAGUE):
            rows = payloads(async_to_sync(server.call_tool)("ticket_list", {"overlay": "t3-teatree"}))

        assert ticket.pk in {row["id"] for row in rows}

    def test_is_refused_a_write_on_a_subject_not_proven_theirs(self) -> None:
        server = _full_server()

        with acting_as(_COLLEAGUE), pytest.raises(ToolError) as refused:
            async_to_sync(server.call_tool)("pr_create", {"ticket": "42"})

        assert str(refused.value) == "pr_create refused: ticket 42 is not yours."

    def test_is_refused_the_review_channel_check(self) -> None:
        refusal = _refusal(_full_server(), _COLLEAGUE, "review_request_check")

        assert refusal == "review_request_check refused: only an admin may use it."


class TestAColleaguesOwnTicket(TestCase):
    def setUp(self) -> None:
        user = get_user_model().objects.create(username=_COLLEAGUE.key.split(":")[1])
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle=user.get_username())

    def _call(self, tool: str, arguments: dict[str, object]) -> object:
        with acting_as(_COLLEAGUE):
            return async_to_sync(_full_server().call_tool)(tool, arguments)

    def _refused(self, tool: str, arguments: dict[str, object]) -> str:
        with pytest.raises(ToolError) as refused:
            self._call(tool, arguments)
        return str(refused.value)

    def test_their_pr_create_reaches_the_shipping_seam(self) -> None:
        ticket = TicketFactory(requested_by=_COLLEAGUE.key)

        with patch("teatree.mcp.write_tools.run_command", return_value={"ok": True}) as run_command:
            self._call("pr_create", {"ticket": str(ticket.pk)})

        assert run_command.call_args.args == ("pr", "create", str(ticket.pk))

    def test_another_persons_ticket_is_refused_before_the_seam(self) -> None:
        ticket = TicketFactory(requested_by="gitlab:someone-else")

        with patch("teatree.mcp.write_tools.run_command") as run_command:
            refusal = self._refused("pr_create", {"ticket": str(ticket.pk)})

        assert refusal == f"pr_create refused: ticket {ticket.pk} is not yours."
        run_command.assert_not_called()

    def test_a_ticket_nobody_is_recorded_on_is_admin_only(self) -> None:
        ticket = TicketFactory(requested_by="")

        assert self._refused("pr_create", {"ticket": str(ticket.pk)}) == (
            f"pr_create refused: ticket {ticket.pk} is not yours."
        )

    def test_a_ticket_they_asked_for_in_slack_is_theirs_and_nobody_elses_is(self) -> None:
        mine = get_user_model().objects.get(username=_COLLEAGUE.key.split(":")[1])
        OperatorIdentity.objects.create(user=mine, platform="slack", handle="U0MINE")
        other = get_user_model().objects.create(username="someone-else")
        OperatorIdentity.objects.create(user=other, platform="gitlab", handle="someone-else")
        OperatorIdentity.objects.create(user=other, platform="slack", handle="U0OTHER")
        own, theirs, unregistered = (
            TicketFactory(requested_by=f"slack:{slack_id}") for slack_id in ("U0MINE", "U0OTHER", "U0NOBODY")
        )

        with patch("teatree.mcp.write_tools.run_command", return_value={"ok": True}) as run_command:
            self._call("pr_create", {"ticket": str(own.pk)})
            refusals = [self._refused("pr_create", {"ticket": str(ticket.pk)}) for ticket in (theirs, unregistered)]

        assert run_command.call_count == 1
        assert refusals == [f"pr_create refused: ticket {ticket.pk} is not yours." for ticket in (theirs, unregistered)]

    def test_their_task_fails_and_another_ones_does_not(self) -> None:
        own = TaskFactory(ticket=TicketFactory(requested_by=_COLLEAGUE.key))
        other = TaskFactory(ticket=TicketFactory(requested_by="slack:U0OTHER"))

        self._call("task_fail", {"task_id": own.pk, "reason": "gave up"})

        own.refresh_from_db()
        assert own.status == Task.Status.FAILED
        assert self._refused("task_fail", {"task_id": other.pk}) == f"task_fail refused: task {other.pk} is not yours."
        other.refresh_from_db()
        assert other.status == Task.Status.PENDING

    def test_a_question_is_theirs_through_its_parked_task(self) -> None:
        own = DeferredQuestion.objects.create(
            question="which way?", parked_task=TaskFactory(ticket=TicketFactory(requested_by=_COLLEAGUE.key))
        )
        other = DeferredQuestion.objects.create(question="which way?", parked_task=TaskFactory())

        with patch("teatree.mcp.question_answer_tool.run_command") as run_command:
            self._call("question_answer", {"question_id": own.pk, "text": "left"})
            refusal = self._refused("question_answer", {"question_id": other.pk, "text": "left"})

        assert run_command.call_count == 1
        assert refusal == f"question_answer refused: question {other.pk} is not yours."

    def test_an_issue_is_theirs_through_its_ticket(self) -> None:
        own, other = "https://gitlab.com/group/repo/-/issues/5", "https://gitlab.com/group/repo/-/issues/6"
        TicketFactory(issue_url=own, requested_by=_COLLEAGUE.key)
        TicketFactory(issue_url=other, requested_by="gitlab:someone-else")

        assert access.owns(_COLLEAGUE, access.Subject(access.SubjectKind.ISSUE, own))
        for url in (other, own + "0"):
            with self.subTest(url=url):
                assert self._refused("gitlab_issue_note", {"issue_url": url, "body": "hi"}) == (
                    f"gitlab_issue_note refused: issue {url} is not yours."
                )

    def test_a_worktree_is_theirs_through_its_ticket_and_an_empty_path_is_nobodys(self) -> None:
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        worktree = WorktreeFactory(ticket=TicketFactory(requested_by=_COLLEAGUE.key))
        worktree.extra = {"worktree_path": str(checkout)}
        worktree.save()

        assert access.owns(_COLLEAGUE, access.Subject(access.SubjectKind.WORKTREE, str(checkout)))
        assert not access.owns(_COLLEAGUE, access.Subject(access.SubjectKind.WORKTREE, ""))
        assert self._refused("worktree_teardown", {"path": ""}) == (
            "worktree_teardown refused: worktree (none given) is not yours."
        )


class TestAnUnknownCaller(TestCase):
    def test_lists_nothing(self) -> None:
        assert _listed(_full_server(), _STRANGER) == set()

    def test_is_refused_every_tool_including_the_reads(self) -> None:
        server = _full_server()

        for tool in sorted(TOOL_ACCESS):
            with self.subTest(tool=tool):
                assert (
                    _refusal(server, _STRANGER, tool) == f"{tool} refused: gitlab:stranger is not a registered person."
                )


class TestAServerStartedWithNoCaller(TestCase):
    def test_refuses_every_tool(self) -> None:
        server = _full_server()

        for tool in sorted(TOOL_ACCESS):
            with self.subTest(tool=tool), pytest.raises(ToolError) as refused:
                contextvars.Context().run(async_to_sync(server.call_tool), tool, {})
            assert str(refused.value) == f"{tool} refused: this caller is not a registered person."


class TestActingAs(TestCase):
    def test_names_the_caller_only_inside_its_scope(self) -> None:
        before = current_caller()
        with acting_as(LOCAL_COLLEAGUE):
            assert current_caller() is LOCAL_COLLEAGUE
        assert current_caller() is before


class TestAToolWithNoAccessEntry(TestCase):
    def test_is_refused_even_to_an_admin(self) -> None:
        refusal = _refusal(_full_server(), _ADMIN, "unlisted_tool")

        assert refusal == "unlisted_tool refused: it has no entry in the access table."


class _Roles(ConnectorHooks):
    @staticmethod
    def mcp_caller_role(key: str) -> AskerLevel:
        return AskerLevel.ADMIN if key == "gitlab:admin" else AskerLevel.COLLEAGUE


class TestRoleOf(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)

    def test_asks_the_overlay_hook(self) -> None:
        with patch("teatree.mcp.access.get_all_overlays", return_value={"a": _EveryService(_Roles())}):
            assert Caller.person("gitlab:admin", "iap").role is AskerLevel.ADMIN
            assert role_of("gitlab:someone") is AskerLevel.COLLEAGUE

    def test_without_a_hook_nobody_is_known(self) -> None:
        with patch("teatree.mcp.access.get_all_overlays", return_value={"a": _EveryService()}):
            assert role_of("gitlab:admin") is AskerLevel.UNKNOWN


class TestWhoACallerFilesFor(TestCase):
    @staticmethod
    def run_of(asker_level: str, *, bridged: bool) -> Caller:
        task = TaskFactory.create(slack_origin={"asker_level": asker_level})
        return (access.bridged_run_caller if bridged else access.run_caller)(task.pk, colleague=False)

    def test_a_signed_in_person_a_bridged_run_an_admin_asked_for_and_a_local_admin_command_ask(self) -> None:
        bridged = self.run_of("admin", bridged=True)
        with patch("teatree.mcp.access.caller_request", return_value="operator:an-admin"):
            requests = (_ADMIN.request(), bridged.request(), LOCAL_ADMIN.request())

        assert requests == ("gitlab:admin", bridged.key, "operator:an-admin")

    def test_a_run_off_the_bridge_a_run_nobody_admin_asked_for_and_an_unrecognised_local_caller_do_not(self) -> None:
        with patch("teatree.mcp.access.caller_request", return_value=""):
            requests = (
                self.run_of("admin", bridged=False).request(),
                self.run_of("colleague", bridged=True).request(),
                _RUN.request(),
                LOCAL_COLLEAGUE.request(),
            )

        assert requests == ("", "", "", "")

    def test_the_owner_his_launcher_names_over_stdio_asks_where_a_local_command_would_not(self) -> None:
        owner = replace(LOCAL_ADMIN, key="gitlab:the-owner")
        with patch("teatree.mcp.access.caller_request", return_value=""):
            assert (owner.request(), LOCAL_ADMIN.request()) == ("gitlab:the-owner", "")

    def test_in_personal_mode_only_the_coordinator_an_admin_talks_to_asks_among_runs(self) -> None:
        bridged = self.run_of("admin", bridged=True)
        coordinator = replace(bridged, tools_beyond_own=access.COORDINATOR_TOOLS)

        with patch.dict("os.environ", {MODE_SETTING: "personal"}):
            requests = (bridged.request(), coordinator.request())

        assert requests == ("", bridged.key)

    def test_any_signed_in_person_asks_in_either_mode(self) -> None:
        for mode in ("personal", "company"):
            with self.subTest(mode), patch.dict("os.environ", {MODE_SETTING: mode}):
                assert (_ADMIN.request(), _COLLEAGUE.request()) == ("gitlab:admin", "gitlab:colleague")
