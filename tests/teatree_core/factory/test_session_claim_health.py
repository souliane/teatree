from datetime import datetime, timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.health_signal import SignalCollection
from teatree.core.factory.operational_health import reconcile_health
from teatree.core.factory.session_claim_health import session_claim_signals
from teatree.core.models import FactoryFigures
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.task_claim import claim_generation
from tests.factories import TaskAttemptFactory, TaskFactory


class SessionClaimHealthTestCase(TestCase):
    def test_a_live_lease_without_a_current_generation_has_unknown_ownership(self) -> None:
        task = TaskFactory(
            status=Task.Status.CLAIMED, claimed_at=None, lease_expires_at=timezone.now() + timedelta(hours=1)
        )
        attempt = TaskAttemptFactory(task=task)
        type(attempt).objects.filter(pk=attempt.pk).update(claim_generation="recorded-generation")
        self._assert_unknown(attempt.pk, "claim ownership")

    def test_a_live_lease_without_an_attempt_generation_has_unknown_ownership(self) -> None:
        now = timezone.now()
        task = TaskFactory(status=Task.Status.CLAIMED, claimed_at=now, lease_expires_at=now + timedelta(hours=1))
        attempt = TaskAttemptFactory(task=task)
        type(attempt).objects.filter(pk=attempt.pk).update(claim_generation="")
        self._assert_unknown(attempt.pk, "claim ownership")

    def test_a_matching_claim_without_a_lease_expiry_has_unknown_ownership(self) -> None:
        task = TaskFactory(status=Task.Status.CLAIMED, claimed_at=timezone.now(), lease_expires_at=None)
        attempt = TaskAttemptFactory(task=task, claim_generation=claim_generation(task))
        self._assert_unknown(attempt.pk, "lease expiry")

    def _assert_unknown(self, attempt_id: int, reading: str) -> None:
        issues = reconcile_health().open_issues
        assert any(f"{reading} for attempt {attempt_id}" in row.summary and "unknown" in row.summary for row in issues)
        assert not any(row.kind == "session_outlived_claim" for row in issues)

    def test_a_replacement_holder_cannot_own_an_attempt_of_the_original_claim(self) -> None:
        now = timezone.now()
        task = TaskFactory(
            status=Task.Status.CLAIMED,
            claimed_at=now,
            claimed_by_session="original",
            lease_expires_at=now + timedelta(hours=1),
        )
        attempt = TaskAttemptFactory(task=task, started_at=now)
        assert not any(row.kind == "session_outlived_claim" for row in reconcile_health().open_issues)
        Task.objects.filter(pk=task.pk).update(claimed_by_session="replacement")
        assert any(row.fingerprint == f"session-outlived-claim:{attempt.pk}" for row in reconcile_health().open_issues)


def _publish_sessions(sessions: object, *, at: datetime | None = None) -> None:
    FactoryFigures.objects.publish("worker", {}, now=at or timezone.now(), live_sessions=sessions)


def _facts(task: Task, *, attempt: str = "fence-a", elapsed: float = 30.0) -> dict[str, object]:
    return {
        "task": task.pk,
        "attempt": attempt,
        "phase": "coding",
        "model": "claude-opus-4-8",
        "elapsed_seconds": elapsed,
    }


class PublishedSessionClaimHealthTestCase(TestCase):
    def test_a_registered_session_without_an_attempt_row_is_seen_once_its_lease_expires(self) -> None:
        now = timezone.now()
        task = TaskFactory(
            status=Task.Status.CLAIMED, claimed_at=now - timedelta(minutes=5), lease_expires_at=now + timedelta(hours=1)
        )
        _publish_sessions([_facts(task)])

        assert session_claim_signals() == SignalCollection()

        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        _publish_sessions([_facts(task)])
        (finding,) = session_claim_signals().signals
        assert finding.fingerprint == "session-outlived-claim:fence-a"
        assert f"task {task.pk}" in finding.summary
        assert not TaskAttempt.objects.exists()

    def test_a_session_older_than_its_tasks_current_claim_has_outlived_it(self) -> None:
        now = timezone.now()
        task = TaskFactory(status=Task.Status.CLAIMED, claimed_at=now, lease_expires_at=now + timedelta(hours=1))
        _publish_sessions([_facts(task, elapsed=600.0)])

        (finding,) = session_claim_signals().signals
        assert finding.fingerprint == "session-outlived-claim:fence-a"

    def test_a_stale_or_partly_unreadable_session_list_is_unread_and_keeps_the_readable_sessions(self) -> None:
        released = TaskFactory(status=Task.Status.COMPLETED)
        _publish_sessions([_facts(released), {"task": "not-a-task"}])

        collection = session_claim_signals()
        assert [signal.fingerprint for signal in collection.signals] == ["session-outlived-claim:fence-a"]
        assert collection.unread == ("worker session inventory: 1 published sessions could not be read",)

        _publish_sessions([_facts(released)], at=timezone.now() - timedelta(minutes=10))
        collection = session_claim_signals()
        assert collection.signals == ()
        assert collection.unread[0].startswith("worker session inventory: the worker's session list is older than")

    def test_the_previous_image_publishes_no_session_list_which_reads_as_unknown(self) -> None:
        FactoryFigures.objects.publish("worker", {}, now=timezone.now())

        assert session_claim_signals().unread == ("worker session inventory: the worker published no session list",)
