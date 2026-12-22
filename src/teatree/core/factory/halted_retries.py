"""Live health signals for failed tasks whose automatic retries stopped."""

import hashlib
import re
from datetime import datetime

from django.db.models import Max

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.factory.stuck_ticket_halt import ticket_halt_is_current
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import (
    HALT_STAMP,
    MISSING_ANTI_VACUITY_REFUSAL,
    FailureKind,
    classify_failure,
)
from teatree.core.modelkit.ticket_card_title import shown_ticket_title
from teatree.core.models import Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.review_target import review_target_for_task, verdict_at
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.stall_escalation import recorded_route
from teatree.core.models.ticket_external_review import live_failed_tasks, live_tickets
from teatree.core.ref_render import render_ref

_EXCEPTION_TYPE = re.compile(r"(?m)^([A-Z][A-Za-z0-9]{0,60}(?:Error|Exception))\b")


def _review_still_owed(task: Task, *, halted_at: datetime | None) -> bool:
    if normalize_phase(task.phase) not in VERDICT_REVIEW_PHASES:
        return False
    target = review_target_for_task(task)
    if target is None:
        return False
    verdict = verdict_at(target)
    if verdict is not None and verdict.verdict != ReviewVerdict.Verdict.UNVERIFIED:
        return False
    if halted_at is None:
        return True
    later = ReviewVerdict.objects.for_pr(target.slug, target.pr_id).filter(recorded_at__gt=halted_at)
    return not later.exclude(verdict=ReviewVerdict.Verdict.UNVERIFIED).exists()


def _closed_cause(error: str) -> str:
    """The failure class, plus the exception type when the error ends in one — the message only for a fixed wording."""
    if not error:
        return "no recorded error"
    if error.startswith(MISSING_ANTI_VACUITY_REFUSAL):
        return MISSING_ANTI_VACUITY_REFUSAL
    label = FailureKind(classify_failure(error)).label
    exception_types = _EXCEPTION_TYPE.findall(error)
    return f"{label} / {exception_types[-1]}" if exception_types else label


def halted_retry_signals() -> SignalCollection:
    halted = live_failed_tasks(
        Task.objects.filter(status=Task.Status.FAILED, execution_reason__contains=HALT_STAMP)
        .exclude(failure_kind=FailureKind.CANCELLED)
        .select_related("ticket")
        .prefetch_related("attempts"),
        settled=Ticket.released_or_held_states(),
    )
    completed = {
        (row["ticket_id"], row["phase"]): row["latest"]
        for row in Task.objects.filter(status=Task.Status.COMPLETED)
        .values("ticket_id", "phase")
        .annotate(latest=Max("pk"))
    }
    signals: dict[tuple[int, str, str], HealthSignal] = {}
    for task in halted:
        if completed.get((task.ticket_id, task.phase), 0) > task.pk:
            continue
        attempts = list(task.attempts.effective().all())
        latest = max(attempts, key=lambda row: row.pk) if attempts else None
        halted_at = latest.ended_at if latest is not None else None
        if task.ticket.state == Ticket.State.PR_OPENED and not _review_still_owed(task, halted_at=halted_at):
            continue
        error = latest.error if latest is not None else ""
        cause = error or task.failure_reason or "no recorded error"
        ticket = render_ref(
            f"#{task.ticket_id}", title=shown_ticket_title(task.ticket.card_description, task.ticket.extra)
        )
        fingerprint = (
            latest.error_fingerprint
            if latest is not None and latest.error_fingerprint
            else hashlib.sha256(cause.encode()).hexdigest()
        )
        what = (
            f"{_closed_cause(error)} ({fingerprint[:12]})"
            if normalize_phase(task.phase) in VERDICT_REVIEW_PHASES
            else cause
        )
        route = recorded_route(task.execution_reason)
        signals[task.ticket_id, task.phase, fingerprint] = HealthSignal(
            fingerprint=f"halted-retries:{task.ticket_id}:{task.phase}:{fingerprint}",
            severity=KnownIssue.Severity.WARNING,
            kind="halted_retries",
            overlay=task.ticket.overlay,
            summary=f"ticket {ticket} stopped retrying {task.phase}: {what}" + (f"; {route}" if route else ""),
            evidence_url=task.ticket.issue_url,
        )
    return SignalCollection(tuple(signals.values()))


def stuck_ticket_halt_signals() -> SignalCollection:
    tickets = live_tickets(
        Ticket.objects.filter(extra__stuck_halt__isnull=False),
        settled=Ticket.released_or_held_states() | {Ticket.State.PR_OPENED},
    )
    signals = []
    for ticket in tickets:
        if not ticket_halt_is_current(ticket):
            continue
        stamp = ticket.extra["stuck_halt"]
        reason = str(stamp["reason"])
        named = render_ref(f"#{ticket.pk}", title=shown_ticket_title(ticket.card_description, ticket.extra))
        signals.append(
            HealthSignal(
                fingerprint=f"stuck-halt:{ticket.pk}:{stamp['newest_task']}:{stamp['reviewed_sha']}",
                severity=KnownIssue.Severity.WARNING,
                kind="halted_retries",
                overlay=ticket.overlay,
                summary=f"ticket {named} stopped redispatching: {reason}",
                evidence_url=ticket.issue_url,
            )
        )
    return SignalCollection(tuple(signals))
