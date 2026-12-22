"""The live factory's stuck sweep retries a review a push re-armed on a delivered reviewer ticket."""

from django.test import TestCase

from teatree.core.models import Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.review_target import review_target_for_task
from teatree.core.repair_loop import max_phase_iterations
from teatree.started_tickets import asks
from teatree.started_tickets.sweep import sweep
from tests._rearmed_review import (
    LATER_HEAD,
    delivered_review,
    fail_review,
    refused_review_at_pushed_head,
    review_failed_after_a_push_during_its_run,
)
from tests.teatree_started_tickets.test_started_tickets import _DEFECT, _forge_says, _pending


class TestARefusedReviewAtAPushedHeadIsRetried(TestCase):
    def test_it_gets_exactly_one_new_run_whatever_the_earlier_heads_spent(self) -> None:
        review = refused_review_at_pushed_head(failures_before_delivery=max_phase_iterations())

        with _forge_says("open"):
            sweep()
            sweep()

        assert [task.phase for task in _pending(review.ticket)] == ["reviewing"]

    def test_a_push_during_the_re_review_gets_a_review_of_the_head_the_push_armed(self) -> None:
        raced = review_failed_after_a_push_during_its_run(pr_number=41)

        with _forge_says("open"):
            sweep()

        aimed = [(task.phase, getattr(review_target_for_task(task), "head_sha", "")) for task in _pending(raced.ticket)]
        assert aimed == [("reviewing", LATER_HEAD)]

    def test_a_review_failed_at_the_delivered_head_is_left_alone(self) -> None:
        ticket, _ = delivered_review()
        fail_review(Task.objects.create(ticket=ticket, session=ticket.sessions.first(), phase="reviewing"))

        with _forge_says("open"):
            sweep()

        assert _pending(ticket) == []

    def test_the_card_of_an_owed_review_stays_open(self) -> None:
        review = refused_review_at_pushed_head()
        card = DeferredQuestion.objects.create(
            question=_DEFECT,
            dedupe_marker=asks.ask_marker(review.ticket, asks.AskKind.HALT, review.pk),
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            evidence={asks.EVIDENCE_KEY: {}},
        )

        with _forge_says("open"):
            sweep()

        card.refresh_from_db()
        assert (card.dismissed_at, card.dismissed_reason) == (None, "")
