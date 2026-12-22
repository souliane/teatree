"""At the attempt cap the halt card offers an admin-only lift for that phase of that ticket."""

import json

import pytest

from teatree.core.models import Ticket
from teatree.core.models.attempt_cap_lift import admin_lifts
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.owner_question_message import render_text
from teatree.core.repair_loop import max_phase_iterations
from teatree.loop.owner_card_composer import compose_pending
from teatree.started_tickets import asks, ladder, phases
from teatree.started_tickets.rounds import Rounds
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import _failed, _past_deadline, _started
from tests.teatree_started_tickets.test_started_tickets_card_recommendation import _card_after_a_failed_investigation

LIFT = asks.Answer.LIFT.shown_label


def _answer(card: DeferredQuestion, *, via: str, by: str) -> DeferredQuestion:
    answered = card.apply_answer(LIFT, resolved_via=via)
    DeferredQuestionAudit.objects.create(question=answered, action="answered", answer_text=LIFT, resolver_id=by)
    return answered


def _budget_of(ticket) -> tuple[object, int, int, list[str]]:
    ticket.refresh_from_db()
    pending = [task.phase for task in ticket.tasks.filter(status="pending")]
    return (
        ladder.Anchor.read(ticket),
        Rounds.of(ticket, "testing").rerun_spent(),
        max_phase_iterations(ticket, "testing"),
        pending,
    )


_CRASH = "harness crashed: Traceback (most recent call last)"


class TestStartedTicketsAdminLift:
    @pytest.mark.django_db
    def test_the_halt_card_offers_the_lift_never_as_default_and_names_the_attempts_and_tokens(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7801)

        spent = len(phases.phase_attempts(ticket, "testing"))
        assert f"{spent} attempts so far" in card.evidence["failure"]
        assert "tokens spent" in card.evidence["failure"]
        assert card.evidence["why"].startswith(f"Stopped after {spent} attempts, ")
        assert card.evidence["why"].endswith(" tokens.")
        options = json.loads(card.options_json)
        assert LIFT in [option["label"] for option in options]
        assert LIFT not in [option["label"] for option in options if option.get("recommended")]
        assert card.evidence["quoted"]
        assert asks.default_answer(asks.AskKind.HALT, recommended="lift") is not asks.Answer.LIFT
        assert asks.read_answer("lift the cap") is asks.Answer.LIFT

    @pytest.mark.django_db
    def test_an_admin_lift_answer_records_the_lift_and_carries_the_phase_on_without_resetting_it(self) -> None:
        ticket, card = _card_after_a_failed_investigation(138)
        window = ladder.Anchor.read(ticket)
        spent = len(phases.phase_attempts(ticket, "testing", since=window.at if window else None))

        outcome = ladder.apply_answer(ticket, LIFT, phase="testing", source=_answer(card, via="slack", by="slack:U0A"))

        ticket.refresh_from_db()
        [lift] = admin_lifts(ticket, "testing")
        assert (lift.admin, lift.card, lift.ceiling) == ("slack:U0A", card.pk, spent + max_phase_iterations())
        assert max_phase_iterations(ticket, "testing") == spent + max_phase_iterations()
        assert ladder.Anchor.read(ticket) == window
        assert outcome.startswith("lifted")

    @pytest.mark.django_db
    def test_a_policy_or_agent_lift_answer_lifts_nothing_and_schedules_nothing(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7803)
        before = ticket.tasks.count()

        outcome = ladder.apply_answer(ticket, LIFT, phase="testing", source=_answer(card, via="policy", by="loop"))

        ticket.refresh_from_db()
        assert admin_lifts(ticket, "testing") == []
        assert ticket.tasks.count() == before
        assert outcome.startswith("none")

    @pytest.mark.django_db
    def test_a_dismissed_halt_card_never_changes_the_attempt_budget_of_its_ticket(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7804)
        before = _budget_of(ticket)
        DeferredQuestion.consume(card.pk, dismissed_reason="dismissed")

        sweep()
        sweep()

        assert _budget_of(ticket) == before
        assert before[3] == []

    @pytest.mark.django_db
    def test_an_expired_halt_card_takes_no_default_and_never_changes_the_attempt_budget(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7805)
        before = _budget_of(ticket)
        _past_deadline(card)

        sweep()

        card.refresh_from_db()
        assert (card.answered_at, card.resolved_via) == (None, "")
        assert _budget_of(ticket) == before
        assert "I bump this card until you answer" in card.evidence["if_unanswered"]

    @pytest.mark.django_db
    def test_a_policy_answer_on_a_halt_card_moves_no_budget(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7806)
        before = _budget_of(ticket)
        answered = card.apply_answer(asks.Answer.REWORK.shown_label, resolved_via=DeferredQuestion.ResolvedVia.POLICY)

        outcome = ladder.apply_answer(ticket, answered.answer_text, phase="testing", source=answered)

        assert outcome.startswith("none")
        assert _budget_of(ticket) == before

    @pytest.mark.django_db
    def test_a_halt_whose_attempts_all_failed_on_infrastructure_is_the_only_automatic_retry_and_keeps_the_count(
        self,
    ) -> None:
        ticket = _started(7811, state=Ticket.State.CODED)
        for _ in range(5):
            _failed(ticket, "testing", error=_CRASH, hours_ago=0)

        sweep()

        ticket.refresh_from_db()
        assert ladder.Anchor.read(ticket) is None
        assert [task.phase for task in ticket.tasks.filter(status="pending")] == ["testing"]

    @pytest.mark.django_db
    def test_nothing_but_an_admin_answer_moves_the_count(self) -> None:
        ticket = _started(7812, state=Ticket.State.CODED)

        for via in ("escalation", "operational recovery", "evidence", "a sweep that lifts the cap"):
            with pytest.raises(ValueError, match="without an admin"):
                ladder.Anchor.write(ticket, phase="testing", via=via)
        ladder.Anchor.write(ticket, phase="testing", via="answer:rework")

    @pytest.mark.django_db
    def test_the_card_composer_keeps_the_attempts_and_tokens_line_word_for_word(self) -> None:
        _, card = _card_after_a_failed_investigation(7813)
        spend = card.evidence["why"]
        assert spend.startswith("Stopped after ")

        def one_shot(_facts: str) -> str:
            return json.dumps({"decide": "ask", "reason": "", "question": "Try it again?", "why": "It kept failing."})

        compose_pending(one_shot=one_shot)

        card.refresh_from_db()
        assert card.evidence["why"] == spend
        assert spend in render_text(card)
