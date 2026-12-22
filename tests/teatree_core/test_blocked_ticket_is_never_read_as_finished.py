"""A ticket a blocked step set aside is waiting on a person to the sweep: never finished, never re-driven."""

from django.test import TestCase

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import Task, Ticket
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, Parked, blocked
from teatree.started_tickets.intake import started_work_holds_intake
from tests._owner_channel import answer_on_slack
from tests.teatree_started_tickets.test_started_tickets import _failed, _outcome_of, _started


def _blocked_on(task: Task) -> Parked:
    verdict = blocked(
        BlockedStep(
            cause=BlockedCause.REPEATED_FAILURE,
            subject="the same test failing the same way",
            ask="The same test failed again, so what approach should the next round take?",
            stuck="The same test fails after each fix round.",
            checked=("The test failed at three different heads.",),
            options=(
                CardOption(
                    "Smaller steps", "I continue with the smallest change that fixes the test.", recommended=True
                ),
                CardOption("One more round", "I continue one more round with the failing test named."),
            ),
            task=task,
        )
    )
    assert isinstance(verdict, Parked)
    return verdict


class TestABlockedTicketIsWaitingOnAPerson(TestCase):
    def test_the_sweep_reads_it_as_waiting_and_starts_nothing_on_it(self) -> None:
        ticket = _started(145, state=Ticket.State.CODED)
        _blocked_on(_failed(ticket, "testing"))
        tasks_before = ticket.tasks.count()

        outcome = _outcome_of(ticket)

        assert (outcome.kind, "owner question" in outcome.reason) == ("waiting", True)
        assert ticket.tasks.count() == tasks_before
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED

    def test_its_deferred_step_runs_once_answered_and_never_holds_intake_meanwhile(self) -> None:
        ticket = _started(146, state=Ticket.State.CODED)
        failed = _failed(ticket, "testing")
        parked = _blocked_on(failed)

        assert _outcome_of(ticket).kind == "waiting"
        assert started_work_holds_intake(ticket.overlay, 5) == ""

        answer_on_slack(parked.question, "Run the tests again on a fresh database")

        [resumed] = Task.objects.filter(parent_task=failed)
        assert resumed.status == Task.Status.PENDING
        assert "Run the tests again on a fresh database" in resumed.execution_reason
        assert started_work_holds_intake(ticket.overlay, 5) == ""
