import shutil
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import (
    GIT_READS_UNSETTLED_PREFIX,
    INTERRUPTION_SUMMARY_PREFIX,
    FailureKind,
    RecoveryStrategy,
    recovery_strategy,
)
from teatree.core.models import NOOP_OVER_COMPLETED_MARKER, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.checkout_exit import CheckoutExit, checkout_exit_scope
from teatree.core.models.errors import LeaseLostError
from teatree.core.models.task_attempt_settlement import complete_with_strict_lease
from teatree.core.models.task_claim import _refuse_lost_lease
from tests._db_failure import database_failure
from tests._merge_chain_fixtures import planned_ticket
from tests.factories import merge_safe_review_verdict
from tests.teatree_core.models._shared import _advance_ticket_to_tested, _init_repo_with_branch

PASSED_TESTS = {"tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}


class TestAGreenResultOnACheckoutGitCannotRead(TestCase):
    def test_is_kept_on_its_attempt_and_retried_while_the_ticket_holds(self) -> None:
        ticket = planned_ticket(Ticket.State.CODED)
        not_a_checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        Worktree.objects.create(
            ticket=ticket, repo_path="backend", branch="work", extra={"worktree_path": str(not_a_checkout)}
        )
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="testing"), phase="testing"
        )
        task.claim(claimed_by="worker")

        attempt = task.complete_with_attempt(exit_code=0, result=PASSED_TESTS)

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert attempt.result == PASSED_TESTS
        assert task.status == Task.Status.FAILED
        assert recovery_strategy(task.failure_kind) is RecoveryStrategy.RETRY
        assert ticket.state == Ticket.State.CODED


class TestAReviewOnACheckoutGitCannotRead(TestCase):
    def test_is_kept_on_a_failed_attempt_and_retried_while_the_ticket_holds(self) -> None:
        ticket = Ticket.objects.create()
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo"
        _init_repo_with_branch(checkout, branch="feature", commits_ahead=1)
        Worktree.objects.create(
            ticket=ticket, repo_path=str(checkout), branch="feature", extra={"worktree_path": str(checkout)}
        )
        _advance_ticket_to_tested(ticket)
        ticket.record_anti_vacuity_attestation("a" * 40, "AC covered", [], no_new_tests=True)
        ticket.record_review_context(ticket.issue_url, ["the requirements"], "Compared the change with them.")
        task = ticket.tasks.get(phase="reviewing", status=Task.Status.PENDING)
        task.claim(claimed_by="worker")
        shutil.rmtree(checkout / ".git")
        verdict = {"review_verdict": merge_safe_review_verdict()}

        attempt = task.complete_with_attempt(result=verdict)

        task.refresh_from_db()
        ticket.refresh_from_db()
        assert attempt.result == verdict
        assert attempt.error.startswith(GIT_READS_UNSETTLED_PREFIX)
        assert task.status == Task.Status.FAILED
        assert recovery_strategy(task.failure_kind) is RecoveryStrategy.RETRY
        assert ticket.state == Ticket.State.TESTED


class TestTaskAttemptSettlement(TestCase):
    def test_a_historical_late_interruption_does_not_displace_the_effective_result(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        missing_summary = task.attempts.create(ended_at=timezone.now(), exit_code=0, result={})
        null_summary = task.attempts.create(ended_at=timezone.now(), exit_code=0, result={"summary": None})
        recorded = task.attempts.create(ended_at=timezone.now(), exit_code=0, result={"summary": "Result kept"})
        quoted = task.attempts.create(
            ended_at=timezone.now(),
            exit_code=0,
            result={"summary": f"The log mentioned {NOOP_OVER_COMPLETED_MARKER}checkpoint"},
        )
        for prefix in ("", "Partial explanation — ", "Done. ", INTERRUPTION_SUMMARY_PREFIX):
            task.attempts.create(
                ended_at=timezone.now(),
                exit_code=0,
                result={"summary": f"{prefix}{NOOP_OVER_COMPLETED_MARKER}run interrupted"},
            )
        for summary in (
            "operator pause — the claim had moved on",
            "deployment checkpoint — the claim had moved on, so the row was left alone",
        ):
            task.attempts.create(
                ended_at=timezone.now(),
                exit_code=0,
                result={"summary": summary},
            )

        assert list(task.attempts.effective().order_by("pk")) == [missing_summary, null_summary, recorded, quoted]

    def test_late_failure_after_completion_records_interruption(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker", claimed_by_session="run-1")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        attempt = task.complete_with_attempt(exit_code=1, error="run failed", result={"detail": "kept"})

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.exit_code == 0
        assert attempt.error == ""
        assert "already completed" in str(attempt.result["summary"])
        assert NOOP_OVER_COMPLETED_MARKER in str(attempt.result["summary"])
        assert attempt.result["detail"] == "kept"
        assert task.attempts.count() == 1
        assert not task.attempts.effective().exists()

    def test_late_failure_after_cancellation_keeps_run_error(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker", claimed_by_session="run-1")
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.FAILED,
            failure_reason="cancelled: operator stopped the run",
            failure_kind=FailureKind.CANCELLED,
        )

        attempt = task.complete_with_attempt(exit_code=1, error="run interrupted")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_reason == "cancelled: operator stopped the run"
        assert attempt.error.startswith("cancelled: operator stopped the run (run interrupted: ")
        assert attempt.result["run_error"] == "run interrupted"
        assert "cancelled: operator stopped the run" in str(attempt.result["summary"])
        assert task.attempts.count() == 1

    def test_late_failure_after_reclaim_records_lease_loss(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker-a", claimed_by_session="run-a")
        Task.objects.filter(pk=task.pk).update(claimed_by="worker-b")

        attempt = task.complete_with_attempt(exit_code=1, error="run failed")

        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "worker-b"
        assert attempt.error.startswith("stuck_loop: lease lost for task")
        assert "run failed" in attempt.error
        assert task.attempts.count() == 1

    def test_a_late_attempt_does_not_hide_the_owners_question(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker")
        TaskAttempt.objects.create(task=task, result={"needs_user_input": True})
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        task.complete_with_attempt(exit_code=1, error="late exit")
        task.refresh_from_db()

        assert task._last_attempt_needs_user_input()

    def test_lease_loss_after_precheck_reclassifies_one_record(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker", claimed_by_session="run-1")

        def check_then_complete(checked: Task) -> None:
            _refuse_lost_lease(checked)
            Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        with mock.patch(
            "teatree.core.models.task_attempt_settlement._refuse_lost_lease", side_effect=check_then_complete
        ):
            attempt = task.complete_with_attempt(exit_code=1, error="run failed")

        task.refresh_from_db()
        attempt.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert attempt.exit_code == 0
        assert attempt.outcome == TaskAttempt.Outcome.SUCCESS
        assert attempt.error == ""
        assert attempt.error_fingerprint == ""
        assert task.attempts.count() == 1

    def test_lease_loss_after_success_write_cannot_publish_success(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker", claimed_by_session="run-1")
        original_create = TaskAttempt.objects.create
        published: list[str] = []

        def create_and_queue_publish(**kwargs: object) -> TaskAttempt:
            attempt = original_create(**kwargs)
            if kwargs["exit_code"] == 0 and kwargs["error"] == "":
                transaction.on_commit(lambda: published.append("success"))
            return attempt

        with (
            self.captureOnCommitCallbacks(execute=True),
            mock.patch.object(TaskAttempt.objects, "create", side_effect=create_and_queue_publish),
            mock.patch.object(Task, "complete", side_effect=LeaseLostError("rival claimed task")),
        ):
            attempt = task.complete_with_attempt(exit_code=0)

        attempt.refresh_from_db()
        assert published == []
        assert attempt.error.startswith("stuck_loop:")
        assert task.attempts.count() == 1

    def test_strict_lease_rolls_back_attempt_when_completion_loses_lease(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))

        with (
            pytest.raises(LeaseLostError),
            transaction.atomic(),
            mock.patch.object(Task, "complete", side_effect=LeaseLostError("rival claimed task")),
        ):
            complete_with_strict_lease(task, {"summary": "review skipped"})

        assert task.attempts.count() == 0

    def test_checkout_exit_settles_before_the_write_transaction_opens(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker", claimed_by_session="run-1")
        outside_the_write = len(connection.savepoint_ids)
        depths: list[int] = []

        def prepare(*_args: object) -> CheckoutExit:
            depths.append(len(connection.savepoint_ids))
            return CheckoutExit(release=True)

        with checkout_exit_scope(prepare):
            task.complete_with_attempt(exit_code=0)

        assert depths == [outside_the_write]


class TestTaskAttemptSettlementRetry(TransactionTestCase):
    """The retry on a lock timeout runs outside any open transaction, so these tests open none."""

    def test_complete_with_attempt_retries_a_locked_attempt_write(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        original_create = TaskAttempt.objects.create
        calls = 0

        def create_after_lock(**kwargs: object) -> TaskAttempt:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise database_failure()
            return original_create(**kwargs)

        with mock.patch.object(TaskAttempt.objects, "create", side_effect=create_after_lock):
            attempt = task.complete_with_attempt(exit_code=1, error="run failed")

        assert calls == 2
        assert attempt.pk is not None
        assert task.attempts.count() == 1

    def test_a_lost_lease_attempt_write_is_retried_when_the_database_is_locked(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        task.claim(claimed_by="worker-a", claimed_by_session="run-a")
        Task.objects.filter(pk=task.pk).update(claimed_by="worker-b")
        original_create = TaskAttempt.objects.create
        calls = 0

        def create_after_lock(**kwargs: object) -> TaskAttempt:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise database_failure()
            return original_create(**kwargs)

        with mock.patch.object(TaskAttempt.objects, "create", side_effect=create_after_lock):
            attempt = task.complete_with_attempt(exit_code=1, error="run failed")

        assert calls == 2
        assert attempt.error.startswith("stuck_loop: lease lost")
