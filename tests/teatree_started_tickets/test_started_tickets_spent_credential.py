"""A run refused for an out-of-credit key says nothing about the work: it never halts a ticket or opens a triage."""

from django.test import TestCase

from teatree.core.models import Ticket
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.started_tickets import phases
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import _failed, _owner_questions, _started

_OUT_OF_CREDIT = LimitMatch(phrase="credit balance is too low", cause=LimitCause.API_CREDIT).as_reason()


class TestOutOfCreditRunsNeverHaltATicket(TestCase):
    def test_many_out_of_credit_runs_spend_no_attempt_and_open_no_investigation_or_halt_card(self) -> None:
        ticket = _started(5201, state=Ticket.State.PLAN_RECORDED)
        for _ in range(6):
            _failed(ticket, "coding", error=_OUT_OF_CREDIT)

        outcomes = [outcome for outcome in sweep() if outcome.ticket == ticket.pk]

        assert phases.phase_attempts(ticket, "coding") == []
        assert [outcome.kind for outcome in outcomes] != ["halted"]
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert _owner_questions() == []
