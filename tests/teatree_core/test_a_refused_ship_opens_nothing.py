"""A shipping run whose pull request was refused leaves its ticket where it was, and no second route opens it."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.modelkit.task_failure_taxonomy import OWNER_STOP_REFUSAL_PREFIX
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.tasks import execute_ship
from tests.teatree_core._refused_ship_kit import BRANCH, PR_URL, RefusedShip

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

QUESTION = "May I open this pull request with the browser check waived, since this machine has no Docker to run it?"
#: What a run returned after its pull request was refused: one checked fact names a tool, which no card may show.
NOT_OPENED: dict[str, object] = {
    "summary": "The pull request is NOT opened: the browser check could not run here, and only a waiver skips it.",
    "commands_executed": ["pr_create ticket=61 -> refused: [gate:visual_qa] DID NOT RUN", "t3 push 61 -> nothing"],
    "needs_user_input": True,
    "user_input_kind": "credentials",
    "user_input_checked": [
        "pr_create refused at the browser check: this lane has no Docker",
        "Only a person's waiver can skip this check",
    ],
    "user_input_reason": QUESTION,
    "user_input_card": {
        "why": "The check needs the running pages, and this machine can start none.",
        "blocker": "Opening the pull request is refused until the check runs or you waive it.",
        "options": [
            {"label": "Waive it once", "description": "I open the pull request without it.", "recommended": True},
            {"label": "Wait", "description": "The pull request stays closed until the check can run."},
        ],
    },
}
IN_PLAIN_WORDS = ["The browser check could not run here", "Only a person's waiver can skip this check"]


class TestTheRunSaysItsPullRequestIsNotOpen(RefusedShip):
    def setUp(self) -> None:
        super().setUp()
        self.shipping = self.shipping_task()
        self.refused = self.pr_create()
        assert "DID NOT RUN" in str(self.refused["error"])

    def test_a_question_the_card_checks_refuse_is_asked_again_and_the_ticket_does_not_ship(self) -> None:
        attempt = record_result_envelope(self.shipping, NOT_OPENED, phase="shipping")

        self.shipping.refresh_from_db()
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert self.shipping.status == Task.Status.FAILED
        assert self.state() == Ticket.State.SELF_REVIEWED
        self.assert_nothing_opened()

    def test_a_question_in_plain_words_waits_for_the_admin_and_the_ticket_with_it(self) -> None:
        record_result_envelope(self.shipping, NOT_OPENED | {"user_input_checked": IN_PLAIN_WORDS}, phase="shipping")

        assert self.state() == Ticket.State.SELF_REVIEWED
        assert DeferredQuestion.owner_pending().get(parked_task=self.shipping).question == QUESTION
        self.assert_nothing_opened()

    def test_a_run_that_asks_nothing_leaves_the_refusal_as_the_open_question(self) -> None:
        told = {key: NOT_OPENED[key] for key in ("summary", "commands_executed")}

        record_result_envelope(self.shipping, told, phase="shipping")

        assert self.state() == Ticket.State.SELF_REVIEWED
        [question] = DeferredQuestion.internal_pending()
        assert "the 'shipping' phase completed" in question.question
        assert "DID NOT RUN" in question.question
        self.assert_nothing_opened()


class TestTheShipJobRunsTheSameChecks(RefusedShip):
    def test_a_ship_no_pr_create_checked_is_refused_and_handed_to_a_shipping_run(self) -> None:
        """The run said nothing about a refusal: the job that opens the request asks the browser check itself."""
        self.enterContext(patch("teatree.core.signals.transaction.on_commit"))
        told = {"summary": "pushed and handed over", "commands_executed": ["t3 push 61"]}
        record_result_envelope(self.shipping_task(), told, phase="shipping")
        assert self.state() == Ticket.State.PR_OPENED

        result = execute_ship.call(self.ticket.pk)

        assert result["ok"] is False
        assert "DID NOT RUN" in str(result["detail"])
        assert self.state() == Ticket.State.SELF_REVIEWED
        self.assert_nothing_opened()
        [again] = self.ticket.tasks.filter(phase="shipping", status=Task.Status.PENDING)
        assert "no pull request is open" in again.execution_reason
        assert "DID NOT RUN" in again.execution_reason


class TestTheSweepReadsTheTicketBeforeItsRequestExists(RefusedShip):
    """A shipped ticket has no request until its job opened it; the sweep may read it then and wait two hours."""

    def _waits(self, set_by: str) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.PR_OPENED)
        self.ticket.refresh_from_db()
        until = timezone.now() + timedelta(hours=2)
        self.ticket.record_wait("pr_opened with no live PR recorded", until=until, set_by=set_by)

    def _no_task_may_start(self) -> str:
        return Ticket.objects.get(pk=self.ticket.pk).work_wait_reason(phase="e2e")

    def test_its_wait_ends_when_the_request_is_recorded(self) -> None:
        self._waits("started-ticket-sweep")
        assert self._no_task_may_start()

        record_pr_url(self.ticket, PR_URL, BRANCH)

        assert self._no_task_may_start() == ""
        assert not Ticket.objects.filter(pk=self.ticket.pk, recorded_wait_deadline__isnull=False).exists()

    def test_a_wait_a_person_set_stays(self) -> None:
        self._waits("octocat")

        record_pr_url(self.ticket, PR_URL, BRANCH)

        assert "octocat" in self._no_task_may_start()

    def test_a_ship_taken_back_is_not_held_by_it(self) -> None:
        self._waits("started-ticket-sweep")

        assert execute_ship.call(self.ticket.pk)["ok"] is False

        assert self.state() == Ticket.State.SELF_REVIEWED
        assert self.ticket.tasks.filter(phase="shipping", status=Task.Status.PENDING).exists()
