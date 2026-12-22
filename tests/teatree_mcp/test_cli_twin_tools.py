"""The MCP twins of the `t3` commands a plugin-loaded skill names, each reached through ``call_tool``."""

from typing import Any
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.owner_grant import OwnerGrant
from teatree.mcp.access import LOCAL_COLLEAGUE, acting_as
from teatree.mcp.server import build_server
from teatree.utils.os_login import os_login
from tests.teatree_mcp._call_tool_result import payloads as _payloads

_REPO = "acme/widgets"


def _call(tool: str, args: dict[str, Any]) -> Any:
    return _payloads(async_to_sync(build_server().call_tool)(tool, args))[0]


def _refusal(tool: str, args: dict[str, Any]) -> str:
    try:
        return str(async_to_sync(build_server().call_tool)(tool, args))
    except ToolError as refused:
        return str(refused)


class _ThreadSeam:
    def __init__(self) -> None:
        self.replies: list[tuple[str, int, str, str]] = []
        self.resolved: list[tuple[str, int, str, bool]] = []

    def reply_to_discussion(self, repo: str, mr: int, discussion_id: str, body: str) -> tuple[str, int]:
        self.replies.append((repo, mr, discussion_id, body))
        return ("OK replied", 0)

    def resolve_discussion(self, repo: str, mr: int, discussion_id: str, *, resolved: bool = True) -> tuple[str, int]:
        self.resolved.append((repo, mr, discussion_id, resolved))
        return ("OK resolved", 0)


class TestQuestionRecord(TestCase):
    def test_records_an_internal_question_without_a_decision(self) -> None:
        _call("question_record", {"question": "Ship the widget today?"})

        row = DeferredQuestion.objects.get(question__contains="Ship the widget today")
        assert row.is_pending

    def test_a_kind_no_admin_is_asked_about_is_refused_by_the_command(self) -> None:
        result = _refusal("question_record", {"question": "Rename it?", "card": {"decision": "no_such_decision"}})

        assert "not a kind an admin is asked about" in result
        assert not DeferredQuestion.objects.filter(question__contains="Rename it").exists()


class TestGrantList(TestCase):
    def test_lists_the_recorded_grant_with_its_quote_and_scope(self) -> None:
        OwnerGrant.objects.record(quote="go ahead and merge", source="slack:C1:1.2", recorded_by="listener")

        [grant] = _payloads(async_to_sync(build_server().call_tool)("grant_list", {}))

        assert (grant["quote"], grant["source"], grant["recorded_by"]) == (
            "go ahead and merge",
            "slack:C1:1.2",
            "listener",
        )
        assert grant["gates"]


class TestTicketTransition(TestCase):
    def test_runs_the_named_transition_as_the_command_does(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        ticket.record_review_context(
            work_item=f"https://example.test/issues/{ticket.pk}",
            documents=["referenced-specification.pdf"],
            analysis="Compared the implementation with the referenced specification and ticket.",
        )

        _call("ticket_transition", {"ticket_id": ticket.pk, "transition": "reconcile_reviewed"})

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_hold_records_why_and_who_put_it(self) -> None:
        ticket = Ticket.objects.create(overlay="test")

        _call("ticket_transition", {"ticket_id": ticket.pk, "transition": "put_on_hold", "reason": "customer"})

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.ON_HOLD
        assert (ticket.extra["hold"]["reason"], ticket.extra["hold"]["by"]) == ("customer", f"operator:{os_login()}")

    def test_a_hold_without_a_reason_and_a_reason_nothing_records_are_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="test")

        unexplained = _refusal("ticket_transition", {"ticket_id": ticket.pk, "transition": "put_on_hold"})
        unrecorded = _refusal("ticket_transition", {"ticket_id": ticket.pk, "transition": "ignore", "reason": "stale"})

        ticket.refresh_from_db()
        assert "--reason" in unexplained
        assert "--reason" in unrecorded
        assert ticket.state == Ticket.State.NOT_STARTED

    def test_an_unknown_transition_is_refused_and_the_state_kept(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)

        result = _refusal("ticket_transition", {"ticket_id": ticket.pk, "transition": "no_such_transition"})

        ticket.refresh_from_db()
        assert "no_such_transition" in result
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


class TestNotifyPost(TestCase):
    def test_an_empty_channel_is_refused_by_the_command(self) -> None:
        result = _refusal("notify_post", {"channel": " ", "text": "hello"})

        assert "--channel must not be empty" in result


class TestReviewThreadTools(TestCase):
    def setUp(self) -> None:
        self.seam = _ThreadSeam()
        seam = patch("teatree.mcp.review_write_tools.review_post_seam", return_value=self.seam)
        seam.start()
        self.addCleanup(seam.stop)

    def test_a_reply_reaches_the_gated_review_seam(self) -> None:
        result = _call(
            "review_reply_to_discussion", {"repo": _REPO, "mr": 7, "discussion_id": "abc", "body": "Fixed in 1a2b."}
        )

        assert result == {"message": "OK replied", "code": 0}
        assert self.seam.replies == [(_REPO, 7, "abc", "Fixed in 1a2b.")]

    def test_a_resolve_reaches_the_gated_review_seam(self) -> None:
        result = _call("review_resolve_discussion", {"repo": _REPO, "mr": 7, "discussion_id": "abc"})

        assert result == {"message": "OK resolved", "code": 0}
        assert self.seam.resolved == [(_REPO, 7, "abc", True)]

    def test_a_discussion_id_that_is_not_one_never_reaches_the_seam(self) -> None:
        for tool, extra in (("review_reply_to_discussion", {"body": "x"}), ("review_resolve_discussion", {})):
            with self.subTest(tool=tool):
                result = _call(tool, {"repo": _REPO, "mr": 7, "discussion_id": "../../projects/9", **extra})

                assert result["code"] == 2
                assert "is not a discussion id" in result["message"]
        assert (self.seam.replies, self.seam.resolved) == ([], [])


class TestPrPostTestPlan(TestCase):
    def test_a_repository_that_is_not_a_project_path_is_refused_before_the_command(self) -> None:
        with patch("teatree.mcp.cli_twin_tools.run_command") as run_command:
            result = _refusal("pr_post_test_plan", {"mr_iid": 7, "repo": "acme/../../admin"})

        assert "is not a project path" in result
        run_command.assert_not_called()


class TestTicketTransitionIsAdminOnly(TestCase):
    def test_a_colleague_is_refused_even_on_a_ticket_they_asked_for(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        with acting_as(LOCAL_COLLEAGUE):
            result = _refusal("ticket_transition", {"ticket_id": ticket.pk, "transition": "ignore"})

        ticket.refresh_from_db()
        assert result == "ticket_transition refused: only an admin may use it."
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
