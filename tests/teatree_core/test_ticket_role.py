"""Ticket.role: schedule helpers + FSM short-circuit for reviewer-role tickets."""

import pytest
from django.test import TestCase
from django_fsm import TransitionNotAllowed

from teatree.core.models import ReviewVerdict, Task, TaskAttempt, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.ticket_external_review import schedule_external_review
from tests._pr_open_state_stub import mint_open_pr_review
from tests.factories import planned_ticket
from tests.teatree_core.conftest import record_review_context_for_test


class TestTicketRoleField(TestCase):
    def test_role_defaults_to_author(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/issues/1")
        assert ticket.role == Ticket.Role.AUTHOR

    def test_can_create_reviewer_role_ticket(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/pr/1",
            role=Ticket.Role.REVIEWER,
        )
        assert ticket.role == Ticket.Role.REVIEWER


class TestScheduleExternalReview(TestCase):
    def test_creates_reviewing_task_for_reviewer_ticket(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/pr/2",
            role=Ticket.Role.REVIEWER,
        )

        task = mint_open_pr_review(ticket)

        assert task.phase == "reviewing"
        # (reviewer, reviewing) → t3:reviewer is loop-dispatched → in-session.
        assert task.ticket_id == ticket.pk

    def test_refuses_author_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://example.com/issues/3")
        with pytest.raises(InvalidTransitionError):
            schedule_external_review(ticket)

    def test_returns_the_in_flight_reviewing_task_instead_of_minting_a_rival(self) -> None:
        # The FSM scheduler and the stuck-ticket repair sweep both call this behind their
        # own read-time "no active task" pre-check, which is a read-then-write: without a
        # guard at the mint, two dispatchers give one PR two reviewers.
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/pr/7",
            role=Ticket.Role.REVIEWER,
        )

        first = mint_open_pr_review(ticket)
        second = mint_open_pr_review(ticket)

        assert second.pk == first.pk
        assert Task.objects.filter(ticket=ticket, phase="reviewing").count() == 1
        assert ticket.sessions.count() == 1  # a deduped call orphans no session row

    def test_a_terminal_review_task_does_not_suppress_a_fresh_one(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/pr/8",
            role=Ticket.Role.REVIEWER,
        )
        first = mint_open_pr_review(ticket)
        first.fail(reason="the reviewer sub-agent crashed", by_holder=True)

        second = mint_open_pr_review(ticket)

        assert second.pk != first.pk


class TestScheduleCodingRefusesReviewer(TestCase):
    def test_schedule_coding_blocks_reviewer_role(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/pr/4",
            role=Ticket.Role.REVIEWER,
        )
        with pytest.raises(InvalidTransitionError):
            ticket.schedule_coding()


class TestMarkReviewedExternally(TestCase):
    def test_recorded_review_without_context_keeps_task_claimed(self) -> None:
        head = "a" * 40
        ticket = Ticket.objects.create(
            issue_url="https://github.com/acme/widget/pull/5",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": head},
        )
        task = mint_open_pr_review(ticket)
        TaskAttempt.objects.create(task=task, result={"summary": "Review recorded through CLI."})
        ReviewVerdict.record(
            pr_id=5, slug="acme/widget", reviewed_sha=head, verdict="hold", reviewer_identity="cold-reviewer"
        )

        with pytest.raises(TransitionNotAllowed):
            task.complete()

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED

    def test_durable_review_without_returned_verdict_advances(self) -> None:
        head = "a" * 40
        ticket = Ticket.objects.create(
            issue_url="https://github.com/acme/widget/pull/5",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": head},
        )
        task = mint_open_pr_review(ticket)
        record_review_context_for_test(ticket)
        TaskAttempt.objects.create(task=task, result={"summary": "Review recorded through CLI."})
        ReviewVerdict.record(
            pr_id=5, slug="acme/widget", reviewed_sha=head, verdict="hold", reviewer_identity="cold-reviewer"
        )

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED

    def test_transitions_to_review_posted_on_review_complete(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://github.com/acme/widget/pull/5",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "deadbeef" + "0" * 32},
        )
        task = mint_open_pr_review(ticket)
        record_review_context_for_test(ticket)
        TaskAttempt.objects.create(task=task, result={"review_verdict": {"verdict": "merge_safe"}})
        ReviewVerdict.record(
            pr_id=5,
            slug="acme/widget",
            reviewed_sha="deadbeef" + "0" * 32,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer",
        )

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert ticket.state != Ticket.State.DELIVERED
        # The completed review records its discharge at the reviewed head.
        assert ticket.extra["reviewed_sha"] == "deadbeef" + "0" * 32
        assert ticket.extra["discharged_sha"] == "deadbeef" + "0" * 32

    def test_does_not_advance_author_ticket(self) -> None:
        ticket = planned_ticket(overlay="acme", issue_url="https://example.com/issues/6")
        task = ticket.schedule_coding()

        # Author coding tasks should NOT trigger the reviewer short-circuit.
        task.complete()
        ticket.refresh_from_db()
        # Author flow: state stays NOT_STARTED until ticket.start() is called by the orchestrator.
        assert ticket.state != Ticket.State.REVIEW_DELIVERED
        assert ticket.state != Ticket.State.DELIVERED


class TestMarkReviewNoAction(TestCase):
    """#1077: terminal disposition for a no-postable-action external review."""

    def test_consumes_pending_task_and_records_no_action_state(self) -> None:
        """The PENDING reviewing task is terminated and the real outcome stamped.

        Anti-vacuity anchor: pre-#1077 there is no ``mark_review_no_action``
        transition, so this test cannot even resolve the attribute — RED by
        ``AttributeError``. With the fix: ticket → REVIEW_DELIVERED, the reviewing
        Task is COMPLETED (no longer PENDING — the infinite re-queue stops),
        and ``last_review_state`` is ``reviewed_no_action`` (NEVER
        ``approved``, so a later genuine review is not suppressed).
        """
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://gitlab/x/-/merge_requests/1077",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "sha1"},
        )
        task = mint_open_pr_review(ticket)
        assert task.status == Task.Status.PENDING

        ticket.mark_review_no_action()
        ticket.save()

        ticket.refresh_from_db()
        task.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert task.status == Task.Status.COMPLETED
        assert ticket.extra["last_review_state"] == "reviewed_no_action"
        assert ticket.extra["last_review_state"] != "approved"
        assert ticket.extra["reviewed_sha"] == "sha1"

    def test_refuses_author_role_ticket(self) -> None:
        from django_fsm import TransitionNotAllowed

        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://example.com/issues/7",
            extra={"reviewed_sha": "sha1"},
        )
        with pytest.raises(TransitionNotAllowed):
            ticket.mark_review_no_action()

    def test_no_extra_write_when_url_or_sha_missing(self) -> None:
        """Body's ``if self.issue_url and sha`` guard — still terminal, no stamp."""
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://gitlab/x/-/merge_requests/1078",
            role=Ticket.Role.REVIEWER,
        )
        task = mint_open_pr_review(ticket)

        ticket.mark_review_no_action()
        ticket.save()

        ticket.refresh_from_db()
        task.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert task.status == Task.Status.COMPLETED
        assert "last_review_state" not in (ticket.extra or {})
