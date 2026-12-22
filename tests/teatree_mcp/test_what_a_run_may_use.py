"""A run uses the tools of its own ticket, task and pull request; an admin's tool that names none is served by hand."""

from django.test import TestCase

from teatree.core.mcp_tool_group import SubjectKind, ToolAccess, ToolClass
from teatree.core.models import PullRequest
from teatree.mcp.access import (
    _SUBJECT_TICKETS,
    COORDINATOR_TOOLS,
    TOOL_ACCESS,
    Caller,
    bridged_run_caller,
    caller_refusal,
)
from teatree.mcp.run_scope import RunOwn
from teatree.utils.forge import pull_request_url
from tests.factories import TaskFactory, TicketFactory

NOT_ITS_OWN = "is not on this run"
_WRITES_ON_A_TICKET = {
    "task_create": ("ticket", {}),
    "ticket_transition": ("ticket_id", {"transition": "code"}),
    "ticket_visit_phase": ("ticket", {"phase": "coding"}),
    "record_e2e_run": ("ticket", {}),
    "pr_create": ("ticket", {}),
}


def _refusal(caller: Caller, tool: str, **arguments: object) -> str:
    return caller_refusal(caller, tool, TOOL_ACCESS[tool], arguments)


class TestARunActsOnItsOwnWork(TestCase):
    def setUp(self) -> None:
        self.own, self.other = TicketFactory.create(), TicketFactory.create()
        self.coding = TaskFactory.create(ticket=self.own, phase="coding")
        self.run_caller = bridged_run_caller(self.coding.pk, colleague=False)

    def test_it_writes_on_its_own_ticket_only(self) -> None:
        for tool, (argument, step) in _WRITES_ON_A_TICKET.items():
            with self.subTest(tool=tool):
                assert _refusal(self.run_caller, tool, **{argument: self.own.pk}, **step) == ""
                assert NOT_ITS_OWN in _refusal(self.run_caller, tool, **{argument: self.other.pk}, **step)

    def test_it_records_neither_the_tests_nor_the_review_of_its_ticket(self) -> None:
        for transition in ("test", "review", "reconcile_reviewed", "mark_reviewed_externally"):
            with self.subTest(transition=transition):
                refusal = _refusal(self.run_caller, "ticket_transition", ticket_id=self.own.pk, transition=transition)
                assert "the result of the run that does it" in refusal
        for phase in ("testing", "test", "reviewing", "review"):
            with self.subTest(phase=phase):
                refusal = _refusal(self.run_caller, "ticket_visit_phase", ticket=self.own.pk, phase=phase)
                assert "the result of the run that does it" in refusal

    def test_it_completes_its_own_task_and_no_other_of_its_ticket(self) -> None:
        reviewing = TaskFactory.create(ticket=self.own, phase="reviewing")

        assert _refusal(self.run_caller, "task_complete", task_id=self.coding.pk) == ""
        assert NOT_ITS_OWN in _refusal(self.run_caller, "task_complete", task_id=reviewing.pk)

    def test_it_rewrites_the_text_of_its_own_pull_request_only(self) -> None:
        for forge in ("github", "gitlab"):
            own, others, unrecorded = (pull_request_url(forge, "acme/shop", number) for number in (1, 2, 3))
            for ticket, url, number in ((self.own, own, "1"), (self.other, others, "2")):
                PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=url, repo="acme/shop", iid=number)
            with self.subTest(forge=forge):
                tool = f"{forge}_pr_update"
                assert _refusal(self.run_caller, tool, pr_url=own) == ""
                assert NOT_ITS_OWN in _refusal(self.run_caller, tool, pr_url=others)
                assert NOT_ITS_OWN in _refusal(self.run_caller, tool, pr_url=unrecorded)
                assert NOT_ITS_OWN in _refusal(self.run_caller, tool, pr_url="https://example.test/1")

    def test_it_changes_no_setting(self) -> None:
        assert "coordinator run" in _refusal(self.run_caller, "config_setting_set", key="wip_limit", value="1")


class TestAnAdminsCoordinatorReachesEveryTicket(TestCase):
    def setUp(self) -> None:
        self.started = TicketFactory.create()

    def _coordinator(self, asker_level: str) -> Caller:
        task = TaskFactory.create(phase="coordinating", slack_origin={"asker_level": asker_level})
        return bridged_run_caller(task.pk, colleague=False)

    def test_it_reads_and_steers_a_ticket_it_has_just_started(self) -> None:
        coordinator = self._coordinator("admin")

        for tool in ("ticket_get", "pr_for_ticket", "task_list", "worktree_status", "task_create"):
            with self.subTest(tool=tool):
                assert _refusal(coordinator, tool, ticket=self.started.pk) == ""
        assert _refusal(coordinator, "ticket_transition", ticket_id=self.started.pk, transition="put_on_hold") == ""

    def test_it_does_not_say_that_a_ticket_was_tested_or_reviewed(self) -> None:
        for transition in ("test", "review", "reconcile_reviewed"):
            with self.subTest(transition=transition):
                refusal = _refusal(
                    self._coordinator("admin"),
                    "ticket_transition",
                    ticket_id=self.started.pk,
                    transition=transition,
                )
                assert "the result of the run that does it" in refusal

    def test_one_no_admin_asked_for_reads_its_own_ticket_only(self) -> None:
        assert NOT_ITS_OWN in _refusal(self._coordinator("colleague"), "ticket_get", ticket=self.started.pk)


def test_an_admin_tool_that_names_no_subject_is_closed_to_a_run_until_its_entry_serves_it() -> None:
    closed = {tool for tool, access in TOOL_ACCESS.items() if access.closed_to_runs}

    assert ToolAccess(ToolClass.ADMIN_ONLY).closed_to_runs
    assert closed == {"config_setting_set", "question_dismiss", "question_reopen", "ticket_add_repos"}
    assert closed <= COORDINATOR_TOOLS


def test_every_subject_a_tool_names_is_traced_to_a_ticket() -> None:
    named = {access.subject_kind for access in TOOL_ACCESS.values() if access.subject_kind is not None}

    assert named - {SubjectKind.QUESTION} <= set(_SUBJECT_TICKETS)


def test_an_issue_number_is_the_runs_own_ticket_and_never_the_row_that_shares_it() -> None:
    own = RunOwn(task_id=1, ticket_pk=7, ticket_refs=frozenset({"7", "12", "https://example.test/issues/12"}))

    assert (own.ticket_named("12"), own.ticket_named("7")) == ("7", "7")
    assert own.ticket_named("https://example.test/issues/12") == "https://example.test/issues/12"
    assert own.ticket_named("8") == ""
    assert not own.is_ticket(12)
