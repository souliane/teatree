from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.factory.live_sessions import PublishedSession, read_live_sessions
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.task_claim import claim_generation

#: A run claims its task before it opens its session; the published start is rounded, so a claim this close is its own.
_CLAIM_BEFORE_SESSION_TOLERANCE = timedelta(seconds=5)


def running_attempts() -> QuerySet[TaskAttempt]:
    return TaskAttempt.objects.filter(ended_at__isnull=True)


def _outlived(task_pk: int, subject: str, fingerprint: str) -> HealthSignal:
    return HealthSignal(
        fingerprint=f"session-outlived-claim:{fingerprint}",
        severity=KnownIssue.Severity.WARNING,
        kind="session_outlived_claim",
        summary=f"Session for task {task_pk} ({subject}) has outlived its claim",
    )


def _published_session_signals(
    sessions: Iterable[PublishedSession], now: datetime
) -> tuple[list[HealthSignal], list[str]]:
    listed = tuple(sessions)
    tasks = Task.objects.in_bulk({session.task for session in listed}) if listed else {}
    findings: list[HealthSignal] = []
    unread: list[str] = []
    for session in listed:
        task = tasks.get(session.task)
        if task is not None and task.status == Task.Status.CLAIMED:
            if task.lease_expires_at is None or task.claimed_at is None:
                unread.append(f"claim of live session {session.attempt}")
                continue
            if task.lease_expires_at > now and task.claimed_at <= session.started_at + _CLAIM_BEFORE_SESSION_TOLERANCE:
                continue
        findings.append(_outlived(session.task, f"live session {session.attempt}", session.attempt))
    return findings, unread


def session_claim_signals() -> SignalCollection:
    claims = Task.objects.active_claims().filter(pk=OuterRef("task_id"))
    attempts = running_attempts().select_related("task").annotate(has_active_claim=Exists(claims))
    findings: list[HealthSignal] = []
    unread: list[str] = []
    attempted: set[int] = set()
    for attempt in attempts:
        task = attempt.task
        attempted.add(task.pk)
        current = claim_generation(task)
        if task.status == Task.Status.CLAIMED and (task.lease_expires_at is None or attempt.has_active_claim):
            if not current or not attempt.claim_generation:
                unread.append(f"claim ownership for attempt {attempt.pk}")
                continue
            if (
                current == attempt.claim_generation
                and task.claimed_at is not None
                and task.claimed_at <= attempt.started_at
            ):
                if task.lease_expires_at is None:
                    unread.append(f"lease expiry for attempt {attempt.pk}")
                continue
        findings.append(_outlived(task.pk, f"attempt {attempt.pk}", str(attempt.pk)))
    now = timezone.now()
    inventory = read_live_sessions(now)
    if inventory.unread:
        unread.append(f"worker session inventory: {inventory.unread}")
    published = (session for session in inventory.sessions if session.task not in attempted)
    session_findings, session_unread = _published_session_signals(published, now)
    return SignalCollection((*findings, *session_findings), (*unread, *session_unread))
