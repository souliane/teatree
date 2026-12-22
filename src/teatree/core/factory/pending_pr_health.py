"""Health signals for overdue pull request obligations and for review threads that wait behind a held ticket."""

from datetime import datetime, timedelta
from pathlib import Path

from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue, merge_refusal_fingerprint
from teatree.core.models.pending_pull_request import PendingPullRequest

THREADS_IDLE_AFTER = timedelta(hours=2)


def pending_pr_overdue_signals() -> SignalCollection:
    overdue = tuple(
        HealthSignal(
            fingerprint=f"pending-pr:{row.pk}",
            severity=KnownIssue.Severity.WARNING,
            kind="pending_pr_overdue",
            summary=f"pull request obligation for {row.branch} remains overdue: {row.last_error}",
        )
        for row in PendingPullRequest.objects.overdue()
    )
    held = held_review_thread_signals()
    return SignalCollection((*overdue, *held.signals), held.unread)


def held_review_thread_signals(*, directory: Path | None = None, now: datetime | None = None) -> SignalCollection:
    """One warning per open pull request whose review threads sat unanswered past the idle window behind a held ticket.

    A ticket is held when it was never started or a merge refusal is open for it; either way the threads wait for
    nobody, so no run would ever answer them.
    """
    from teatree.core.overlay_loader import OverlayConfigResolver
    from teatree.core.review.pr_inventory import merged_entries, parse_time, read_inventory
    from teatree.core.review.pr_next_action import UNKNOWN, threads_label

    moment = now or timezone.now()
    errors: list[str] = []
    entries = merged_entries(
        read_inventory(directory=directory, errors=errors, active_overlays=OverlayConfigResolver.all_names())
    )
    signals = []
    for entry in entries.values():
        idle_since = parse_time(entry.updated_at)
        no_threads = entry.threads in {threads_label(0), UNKNOWN}
        if no_threads or idle_since is None or moment - idle_since < THREADS_IDLE_AFTER:
            continue
        pull_request = PullRequest.objects.recorded_row(entry.url)
        if pull_request is None or not (hold := _hold(pull_request.ticket)):
            continue
        signals.append(
            HealthSignal(
                fingerprint=f"held-review-threads:{entry.url}",
                severity=KnownIssue.Severity.WARNING,
                kind="held_review_threads",
                overlay=pull_request.overlay,
                evidence_url=entry.url,
                summary=f"{entry.url} has {entry.threads} threads unanswered since {entry.updated_at}: {hold}",
            )
        )
    return SignalCollection(tuple(signals), tuple(errors))


def _hold(ticket: Ticket) -> str:
    if ticket.state == Ticket.State.NOT_STARTED:
        return "its ticket has not been started"
    if KnownIssue.objects.open().filter(fingerprint=merge_refusal_fingerprint(ticket.pk)).exists():
        return "a merge refusal holds its ticket"
    return ""
