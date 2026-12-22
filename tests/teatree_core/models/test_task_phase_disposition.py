"""A self-review HOLD rework loop is bounded per lap: past the cap the factory changes approach, then asks for help."""

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.fix_round_decision import SMALLER_STEPS
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.blocked_step import parked_question
from teatree.core.models.repeated_hold import APPROACH_MARKER, ONE_MORE_FIX
from teatree.core.repair_loop import max_phase_iterations
from tests._owner_channel import assert_a_plain_card
from tests.teatree_core._self_review_helpers import (
    HELD_SHA,
    author_ticket,
    completed_self_review,
    head,
    self_review_result,
)
from tests.teatree_core.conftest import record_testing_pass_for_test

_NEW_HEAD = head(999)


def _apply(task: Task) -> bool:
    with patch.object(Ticket, "has_shippable_diff", return_value=True):
        return task._apply_phase_transition()


def _held_at_distinct_heads(ticket: Ticket, count: int) -> None:
    for index in range(count):
        completed_self_review(ticket, "hold", reviewed_sha=head(index))


class TestTheHoldReworkLoopIsBounded(TestCase):
    def test_at_the_cap_the_next_hold_changes_the_approach_naming_the_blocking_finding_and_asks_nothing(self) -> None:
        ticket = author_ticket()
        _held_at_distinct_heads(ticket, max_phase_iterations())
        latest = completed_self_review(ticket, "hold", reviewed_sha=_NEW_HEAD)

        _apply(latest)
        _apply(latest)

        [rework] = Task.objects.filter(ticket=ticket, phase="coding", parent_task=latest)
        assert APPROACH_MARKER in rework.execution_reason
        assert f"held this change {max_phase_iterations() + 1} times" in rework.execution_reason
        assert "the HOLD branch never re-reads the ticket" in rework.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_when_the_changed_approach_is_held_too_the_factory_asks_for_help_once_and_sets_the_ticket_aside(
        self,
    ) -> None:
        ticket = author_ticket()
        _held_at_distinct_heads(ticket, max_phase_iterations())
        _apply(completed_self_review(ticket, "hold", reviewed_sha=_NEW_HEAD))
        held_again = completed_self_review(ticket, "hold", reviewed_sha=head(998))

        assert _apply(held_again) is False
        assert _apply(held_again) is False

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert not Task.objects.filter(ticket=ticket, phase="coding", parent_task=held_again).exists()
        [question] = DeferredQuestion.objects.all()
        assert parked_question(ticket) == question
        assert [option.label for option in QuestionCard.from_row(question.evidence, question.options_json).options] == [
            SMALLER_STEPS,
            ONE_MORE_FIX,
        ]
        assert f"held the change {max_phase_iterations() + 2} times" in assert_a_plain_card(question)

    def test_the_help_card_is_never_re_raised_once_dismissed_or_answered(self) -> None:
        ticket = author_ticket()
        _held_at_distinct_heads(ticket, max_phase_iterations())
        _apply(completed_self_review(ticket, "hold", reviewed_sha=_NEW_HEAD))
        held_again = completed_self_review(ticket, "hold", reviewed_sha=head(998))
        _apply(held_again)

        DeferredQuestion.objects.update(dismissed_at=timezone.now(), dismissed_reason="seen")
        _apply(held_again)
        DeferredQuestion.objects.update(answered_at=timezone.now(), answer_text=SMALLER_STEPS)
        _apply(held_again)

        assert DeferredQuestion.objects.count() == 1

    def test_below_the_cap_the_hold_still_queues_its_rework(self) -> None:
        ticket = author_ticket()
        _held_at_distinct_heads(ticket, max_phase_iterations() - 1)
        latest = completed_self_review(ticket, "hold", reviewed_sha=_NEW_HEAD)

        _apply(latest)

        assert Task.objects.filter(ticket=ticket, phase="coding", parent_task=latest).exists()
        assert not DeferredQuestion.objects.exists()

    def test_each_hold_review_of_one_unchanged_head_spends_a_lap(self) -> None:
        ticket = author_ticket()
        for _ in range(max_phase_iterations()):
            completed_self_review(ticket, "hold")
        latest = completed_self_review(ticket, "hold")

        _apply(latest)

        [rework] = Task.objects.filter(ticket=ticket, phase="coding")
        assert APPROACH_MARKER in rework.execution_reason

    def test_attempt_rows_and_merge_safe_reviews_do_not_spend_a_lap(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold", reviewed_sha=head(1), attempts=max_phase_iterations() + 1)
        for index in range(max_phase_iterations()):
            completed_self_review(ticket, "merge_safe", reviewed_sha=head(100 + index))
        latest = completed_self_review(ticket, "hold", reviewed_sha=_NEW_HEAD)

        _apply(latest)

        assert Task.objects.filter(ticket=ticket, phase="coding", parent_task=latest).exists()
        assert not DeferredQuestion.objects.exists()


def _lap(ticket: Ticket, *, reviewed_sha: str) -> bool:
    """One HOLD self-review through the real recorder, then its rework and testing; ``False`` once none is queued."""
    review = Task.objects.filter(ticket=ticket, phase="reviewing", status=Task.Status.PENDING).order_by("-pk").first()
    if review is None:
        review = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="review"), phase="reviewing"
        )
    review.claim(claimed_by="self-reviewer")
    with patch.object(Ticket, "has_shippable_diff", return_value=True):
        record_result_envelope(review, self_review_result("hold", reviewed_sha=reviewed_sha), phase="reviewing")
        rework = Task.objects.filter(ticket=ticket, phase="coding", parent_task=review).first()
        if rework is None:
            return False
        rework.claim(claimed_by="coder")
        rework.complete()
        testing = Task.objects.get(ticket=ticket, phase="testing", status=Task.Status.PENDING)
        testing.claim(claimed_by="tester")
        record_testing_pass_for_test(testing)
        testing.complete()
    return True


class TestTheLoopStopsThroughTheRealTransitions(TestCase):
    def _laps_until_stopped(self, ticket: Ticket, *, distinct_heads: bool) -> int:
        laps = 0
        while laps <= 2 * max_phase_iterations():
            if not _lap(ticket, reviewed_sha=head(laps) if distinct_heads else HELD_SHA):
                return laps
            laps += 1
        return laps

    def test_a_rework_that_changes_nothing_ends_in_a_request_for_help_one_lap_after_the_cap(self) -> None:
        ticket = author_ticket()

        laps = self._laps_until_stopped(ticket, distinct_heads=False)

        assert laps == max_phase_iterations() + 1
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        [question] = DeferredQuestion.objects.all()
        assert question.audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_reworks_that_each_move_the_head_end_in_a_request_for_help_too(self) -> None:
        ticket = author_ticket()

        laps = self._laps_until_stopped(ticket, distinct_heads=True)

        assert laps == max_phase_iterations() + 1
        assert DeferredQuestion.objects.count() == 1
