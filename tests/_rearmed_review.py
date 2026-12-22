"""A colleague review delivered at one head, then re-armed at a pushed head, through the real mint and transition."""

from django.utils import timezone

from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.review_target import REVIEW_RUN_HEAD_KEY, pin_review_attempt_head
from teatree.core.models.ticket_external_review import schedule_external_review
from tests._pr_open_state_stub import pr_open_state
from tests.teatree_core.conftest import record_review_context_for_test

PR_URL = "https://github.com/souliane/teatree/pull/{}"
DELIVERED_HEAD = "a1" * 20
PUSHED_HEAD = "b2" * 20
LATER_HEAD = "c3" * 20


def mint_review(ticket: Ticket, head_sha: str) -> Task:
    with pr_open_state(PrOpenState.OPEN):
        review = schedule_external_review(ticket, head_sha=head_sha)
    assert isinstance(review, Task), review
    return review


def fail_review(review: Task, *, error: str = NO_ENVELOPE_ERROR) -> Task:
    TaskAttempt.objects.create(task=review, ended_at=timezone.now(), exit_code=1, error=error)
    Task.objects.filter(pk=review.pk).update(status=Task.Status.FAILED)
    review.refresh_from_db()
    return review


def delivered_review(*, failures_before_delivery: int = 0, pr_number: int = 4718) -> tuple[Ticket, list[Task]]:
    """A reviewer ticket delivered at ``DELIVERED_HEAD``, and the reviews that failed there first."""
    ticket = Ticket.objects.create(role=Ticket.Role.REVIEWER, issue_url=PR_URL.format(pr_number))
    earlier = [fail_review(mint_review(ticket, DELIVERED_HEAD)) for _ in range(failures_before_delivery)]
    review = mint_review(ticket, DELIVERED_HEAD)
    TaskAttempt.objects.create(task=review, ended_at=timezone.now(), exit_code=0)
    Task.objects.filter(pk=review.pk).update(status=Task.Status.COMPLETED)
    ticket.refresh_from_db()
    record_review_context_for_test(ticket)
    ticket.mark_reviewed_externally()
    ticket.save()
    assert ticket.state == Ticket.State.REVIEW_DELIVERED
    assert ticket.extra["discharged_sha"] == DELIVERED_HEAD
    return ticket, earlier


def refused_review_at_pushed_head(*, failures_before_delivery: int = 0, pr_number: int = 4718) -> Task:
    """Delivered at one head, pushed to another, and the review at the pushed head refused."""
    ticket, _ = delivered_review(failures_before_delivery=failures_before_delivery, pr_number=pr_number)
    return fail_review(mint_review(ticket, PUSHED_HEAD))


def review_failed_after_a_push_during_its_run(*, pr_number: int) -> Task:
    """Delivered, pushed, pushed again while the review of the first push ran at it, and that run refused."""
    ticket, _ = delivered_review(pr_number=pr_number)
    review = mint_review(ticket, PUSHED_HEAD)
    review.claim(claimed_by="loop")
    review.ticket.refresh_from_db()
    pin_review_attempt_head(review)
    ticket.refresh_from_db()
    assert mint_review(ticket, LATER_HEAD).pk == review.pk
    ticket.refresh_from_db()
    assert (ticket.extra["reviewed_sha"], ticket.extra[REVIEW_RUN_HEAD_KEY]) == (
        LATER_HEAD,
        {str(review.pk): PUSHED_HEAD},
    )
    return fail_review(review)


def review_failed_before_running(*, pr_number: int) -> Task:
    """Delivered at one head, pushed to another, and the review at the pushed head failed with no run."""
    ticket, _ = delivered_review(pr_number=pr_number)
    review = mint_review(ticket, PUSHED_HEAD)
    review.claim(claimed_by="loop")
    review.fail(reason="test: the claim was never served", by_holder=True)
    return review
