from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.halted_retries import halted_retry_signals, stuck_ticket_halt_signals
from teatree.core.factory.stuck_ticket_halt import record_ticket_halt
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind, classify_failure
from teatree.core.models import ReviewVerdict, Session, Task, TaskAttempt, Ticket
from teatree.core.repair_loop import RecoveryRoute, RepairHalt, StallFacts
from teatree.loop.transient_requeue_halt import _escalate_once
from tests._rearmed_review import delivered_review, fail_review, refused_review_at_pushed_head
from tests.factories import ReviewVerdictFactory, planned_ticket

_PR_ID = 9101
_HEAD = "3c1d9e5ab7f04c2a86d1e90b5a7c3f4812de6b09"


def _halted_review(*, state: str, phase: str = "reviewing") -> Task:
    ticket = Ticket.objects.create(
        issue_url=f"https://github.com/souliane/teatree/pull/{_PR_ID}",
        overlay="teatree",
        role=Ticket.Role.REVIEWER,
        state=state,
        extra={"reviewed_sha": _HEAD},
    )
    session = Session.objects.create(ticket=ticket, overlay=ticket.overlay)
    task = Task.objects.create(
        ticket=ticket,
        session=session,
        phase=phase,
        status=Task.Status.FAILED,
        execution_reason="[repair-halt-parked]",
    )
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="review_unrecorded")
    return task


def _record_verdict(verdict: str) -> None:
    ReviewVerdictFactory(pr_id=_PR_ID, reviewed_sha=_HEAD, verdict=verdict)


class TestHaltedReviewOfAnOpenPr(TestCase):
    def test_halted_review_surfaces_until_a_review_lands_at_its_head(self) -> None:
        _halted_review(state=Ticket.State.PR_OPENED)

        (signal,) = halted_retry_signals().signals
        assert signal.kind == "halted_retries"
        assert "reviewing" in signal.summary
        assert FailureKind(classify_failure("review_unrecorded")).label in signal.summary

        _record_verdict(ReviewVerdict.Verdict.MERGE_SAFE)
        assert not halted_retry_signals().signals

    def test_a_review_by_any_lane_at_a_newer_head_clears_the_row(self) -> None:
        _halted_review(state=Ticket.State.PR_OPENED)
        ReviewVerdictFactory(pr_id=_PR_ID, reviewed_sha="b" * 40, verdict=ReviewVerdict.Verdict.MERGE_SAFE)

        assert not halted_retry_signals().signals

    def test_an_unverified_verdict_at_a_newer_head_does_not_clear_the_row(self) -> None:
        _halted_review(state=Ticket.State.PR_OPENED)
        ReviewVerdictFactory(pr_id=_PR_ID, reviewed_sha="b" * 40, verdict=ReviewVerdict.Verdict.UNVERIFIED)

        assert len(halted_retry_signals().signals) == 1

    def test_a_review_recorded_before_the_halt_does_not_clear_the_row(self) -> None:
        ReviewVerdictFactory(pr_id=_PR_ID, reviewed_sha="c" * 40, verdict=ReviewVerdict.Verdict.MERGE_SAFE)
        ReviewVerdict.objects.update(recorded_at=timezone.now() - timedelta(hours=2))
        _halted_review(state=Ticket.State.PR_OPENED)

        assert len(halted_retry_signals().signals) == 1

    def test_the_row_carries_the_failure_class_and_fingerprint_never_the_free_form_error(self) -> None:
        task = _halted_review(state=Ticket.State.PR_OPENED)
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error="Traceback: leaked-credential-value in /srv/x"
        )

        (signal,) = halted_retry_signals().signals
        assert "leaked-credential-value" not in signal.summary
        assert "/srv/x" not in signal.summary
        assert FailureKind(classify_failure("Traceback: leaked-credential-value")).label in signal.summary

    def test_a_review_halt_names_the_exception_type_and_never_the_message(self) -> None:
        task = _halted_review(state=Ticket.State.PR_OPENED)
        TaskAttempt.objects.create(
            task=task, ended_at=timezone.now(), exit_code=1, error="AssertionError: expected 3 got 4 for /srv/x"
        )

        (signal,) = halted_retry_signals().signals
        assert "AssertionError" in signal.summary
        assert "expected 3" not in signal.summary
        assert "/srv/x" not in signal.summary

    def test_a_review_halt_without_an_attempt_never_shows_the_free_form_reason(self) -> None:
        task = _halted_review(state=Ticket.State.PR_OPENED)
        task.attempts.all().delete()
        Task.objects.filter(pk=task.pk).update(failure_reason="leaked-credential-value in /srv/x")

        (signal,) = halted_retry_signals().signals
        assert "no recorded error" in signal.summary
        assert "leaked-credential-value" not in signal.summary

    def test_an_unverified_verdict_is_not_a_review(self) -> None:
        _halted_review(state=Ticket.State.PR_OPENED)
        _record_verdict(ReviewVerdict.Verdict.UNVERIFIED)

        assert len(halted_retry_signals().signals) == 1

    def test_a_halt_outside_the_review_phases_stays_hidden_once_the_pr_is_open(self) -> None:
        _halted_review(state=Ticket.State.PR_OPENED, phase="coding")

        assert not halted_retry_signals().signals

    def test_a_merged_pr_never_surfaces(self) -> None:
        _halted_review(state=Ticket.State.MERGED)

        assert not halted_retry_signals().signals


class TestHaltedRetrySignals(TestCase):
    def test_halt_names_cause_and_clears_on_successor(self) -> None:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, overlay=ticket.overlay)
        halted = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
            execution_reason="[repair-halt-parked]",
        )
        TaskAttempt.objects.create(task=halted, ended_at=timezone.now(), exit_code=1, error="missing required evidence")

        (signal,) = halted_retry_signals().signals
        assert signal.kind == "halted_retries"
        assert "missing required evidence" in signal.summary

        Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)
        assert not halted_retry_signals().signals

    def test_halt_without_attempt_uses_task_failure_reason(self) -> None:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, overlay=ticket.overlay)
        Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
            execution_reason="[repair-halt-parked]",
            failure_reason="no recorded error",
        )

        (signal,) = halted_retry_signals().signals
        assert "no recorded error" in signal.summary
        assert signal.fingerprint.startswith(f"halted-retries:{ticket.pk}:coding:")

    def test_cancelled_and_settled_halts_are_not_live(self) -> None:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, overlay=ticket.overlay)
        Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
            execution_reason="[repair-halt-parked]",
            failure_kind="cancelled",
        )
        assert not halted_retry_signals().signals

        Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
            execution_reason="[repair-halt-parked]",
        )
        ticket.state = Ticket.State.MERGED
        ticket.save(update_fields=["state"])
        assert not halted_retry_signals().signals


_STALL_ERROR = "the layering check failed in /srv/x"
_STALL = RepairHalt(
    "phase stalled: two consecutive identical failures",
    StallFacts(_STALL_ERROR, RecoveryRoute(candidate=("harness-two", "model-two"))),
)


class TestAStalledHaltNamesItsRoute(TestCase):
    def test_the_row_names_the_repeated_error_and_the_route(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, overlay=ticket.overlay),
            phase="coding",
            status=Task.Status.FAILED,
        )
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=_STALL_ERROR)

        _escalate_once(task, reason=_STALL)

        (signal,) = halted_retry_signals().signals
        assert "the layering check failed" in signal.summary
        assert "Another route: harness-two model-two." in signal.summary

    def test_a_review_row_names_the_route_and_never_the_free_form_error(self) -> None:
        task = _halted_review(state=Ticket.State.PR_OPENED)
        Task.objects.filter(pk=task.pk).update(execution_reason="")
        task.refresh_from_db()

        _escalate_once(task, reason=_STALL)

        (signal,) = halted_retry_signals().signals
        assert "Another route: harness-two model-two." in signal.summary
        assert "/srv/x" not in signal.summary


class TestAHaltOnAReviewOwedAfterDelivery(TestCase):
    """A delivered ticket re-armed at a pushed head still owes that review, so its halts stay visible."""

    def test_a_halted_review_at_the_pushed_head_surfaces(self) -> None:
        review = refused_review_at_pushed_head()
        Task.objects.filter(pk=review.pk).update(execution_reason=HALT_STAMP)

        (signal,) = halted_retry_signals().signals
        assert signal.fingerprint.startswith(f"halted-retries:{review.ticket_id}:reviewing:")

    def test_a_halted_review_at_the_delivered_head_stays_hidden(self) -> None:
        ticket, _ = delivered_review()
        review = fail_review(Task.objects.create(ticket=ticket, session=ticket.sessions.first(), phase="reviewing"))
        Task.objects.filter(pk=review.pk).update(execution_reason=HALT_STAMP)

        assert not halted_retry_signals().signals

    def test_a_stuck_halt_on_the_owed_review_surfaces(self) -> None:
        review = refused_review_at_pushed_head()
        record_ticket_halt(review.ticket, reason="the review stalled")

        (signal,) = stuck_ticket_halt_signals().signals
        assert signal.fingerprint.startswith(f"stuck-halt:{review.ticket_id}:{review.pk}:")
