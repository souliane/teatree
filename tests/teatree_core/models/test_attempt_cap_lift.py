"""An admin lifts the attempt cap for one phase of one ticket, only by answering its card."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.attempt_cap_lift import AttemptCapLiftError, admin_lifts, grant_lift
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.repair_loop import MaxIterationsExceeded, max_phase_iterations, requeue_verdict


def _card(marker: str = "factory-ask:1:halt:7") -> DeferredQuestion:
    return DeferredQuestion.record("Should the factory try again?", dedupe_marker=marker)


def _answered(card: DeferredQuestion, *, by: str = "slack:U0ADMIN", via: str = "slack") -> DeferredQuestion:
    answered = card.apply_answer("lift the cap", resolved_via=via)
    DeferredQuestionAudit.objects.create(question=answered, action="answered", answer_text="lift", resolver_id=by)
    return answered


def _verdict(ticket: Ticket, phase: str, count: int) -> None:
    requeue_verdict(ticket_id=ticket.pk, phase=phase, iteration_count=count, last_two_fingerprints=[], ticket=ticket)


@override_settings(MAX_PHASE_ITERATIONS=5)
class AdminLiftTest(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/issues/130", state=Ticket.State.CODED)

    def test_no_recorded_lift_halts_at_the_global_cap(self) -> None:
        assert max_phase_iterations(self.ticket, "coding") == 5
        with pytest.raises(MaxIterationsExceeded):
            _verdict(self.ticket, "coding", 5)

    def test_an_admin_answer_lifts_one_phase_of_one_ticket_above_what_it_already_spent(self) -> None:
        other = Ticket.objects.create(issue_url="https://example.com/issues/131", state=Ticket.State.CODED)

        grant_lift(self.ticket, "coding", card=_answered(_card()), spent=14, extra_attempts=2)

        assert max_phase_iterations(self.ticket, "coding") == 16
        _verdict(self.ticket, "coding", 15)
        assert max_phase_iterations(self.ticket, "testing") == 5
        assert max_phase_iterations(other, "coding") == 5

    def test_the_default_lift_is_one_more_round(self) -> None:
        grant_lift(self.ticket, "coding", card=_answered(_card()), spent=5)

        assert max_phase_iterations(self.ticket, "coding") == 10

    def test_the_cap_applies_again_once_the_lifted_attempts_are_used(self) -> None:
        card = _answered(_card())
        grant_lift(self.ticket, "coding", card=card, spent=5, extra_attempts=1)

        with pytest.raises(MaxIterationsExceeded):
            _verdict(self.ticket, "coding", 6)
        with pytest.raises(AttemptCapLiftError, match="already"):
            grant_lift(self.ticket, "coding", card=card, spent=6, extra_attempts=1)

        grant_lift(self.ticket, "coding", card=_answered(_card("factory-ask:1:halt:8")), spent=6, extra_attempts=1)
        assert max_phase_iterations(self.ticket, "coding") == 7

    def test_an_unanswered_card_lifts_nothing(self) -> None:
        with pytest.raises(AttemptCapLiftError, match="admin"):
            grant_lift(self.ticket, "coding", card=_card(), spent=5)

        assert max_phase_iterations(self.ticket, "coding") == 5

    def test_a_policy_default_lifts_nothing(self) -> None:
        with pytest.raises(AttemptCapLiftError, match="admin"):
            grant_lift(self.ticket, "coding", card=_answered(_card(), via="policy"), spent=5)

        assert max_phase_iterations(self.ticket, "coding") == 5

    def test_an_agent_identity_is_refused_and_nothing_is_written(self) -> None:
        with pytest.raises(AttemptCapLiftError, match="agent"):
            grant_lift(self.ticket, "coding", card=_answered(_card(), by="coding-agent"), spent=5)

        self.ticket.refresh_from_db()
        assert admin_lifts(self.ticket, "coding") == []
        assert max_phase_iterations(self.ticket, "coding") == 5

    def test_the_lift_is_gone_once_the_ticket_merges_or_is_closed(self) -> None:
        grant_lift(self.ticket, "coding", card=_answered(_card()), spent=5)
        for state in (Ticket.State.MERGED, Ticket.State.IGNORED):
            Ticket.objects.filter(pk=self.ticket.pk).update(state=state)
            self.ticket.refresh_from_db()
            assert max_phase_iterations(self.ticket, "coding") == 5

    def test_a_short_verb_phase_reads_the_same_lift(self) -> None:
        grant_lift(self.ticket, "reviewing", card=_answered(_card()), spent=5, extra_attempts=1)

        assert max_phase_iterations(self.ticket, "review") == 6

    def test_ticket_show_prints_the_lift_with_the_admin_the_time_and_the_card(self) -> None:
        card = _answered(_card())
        grant_lift(self.ticket, "coding", card=card, spent=5, extra_attempts=1)
        lift = admin_lifts(self.ticket, "coding")[0]
        session = Session.objects.create(ticket=self.ticket, agent_id="agent-1")
        task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="the work failed")
        out = StringIO()

        call_command("ticket", "show", str(self.ticket.pk), stdout=out)

        assert "coding: attempt 1/6" in out.getvalue()
        assert f"lifted to 6 by slack:U0ADMIN at {lift.at} (card #{card.pk})" in out.getvalue()
