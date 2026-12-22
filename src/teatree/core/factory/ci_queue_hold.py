"""The hold a busy CI queue puts on work that ends in a push, its health rows, and the admins' two notices.

Each own merge request whose head CI has waited past :data:`SATURATED_AFTER` for its first job is one warning row,
refreshed while it waits. While a fresh one is open, new coding, debugging and shipping wait; reviews and planning go
on. A merge request whose CI could not be read is an information row and holds nothing. An admin is told once when the
hold starts and once when it lifts.
"""

from collections.abc import Collection, Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from django.db.models import Q, QuerySet
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.modelkit.ci_queue import SATURATED_AFTER
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.phases import PUSHING_PHASES, phase_set_spellings
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import NotifyKind, NotifyOptions

if TYPE_CHECKING:
    from teatree.core.managers_task_claim import ClaimCandidate

SATURATED = "ci_queue_saturated"
UNREAD = "ci_queue_unread"
_HELD_PHASES = phase_set_spellings(PUSHING_PHASES)


def _fresh(kind: str, moment: datetime) -> QuerySet[KnownIssue]:
    return KnownIssue.objects.unresolved().filter(kind=kind, last_seen__gte=moment - SATURATED_AFTER)


def holding(moment: datetime | None = None) -> str:
    """The first open wait that holds new pushes, or ``""`` while the CI queue moves."""
    rows = _fresh(SATURATED, moment or timezone.now()).order_by("first_seen")
    return rows.values_list("summary", flat=True).first() or ""


def ci_queue_denial(task: "ClaimCandidate", *, claiming: bool = False) -> str | None:
    """Why *task*, work that ends in a push, may not start while the CI runners are busy."""
    if task.phase not in _HELD_PHASES or (not claiming and task.status != TaskStatus.PENDING):
        return None
    return holding() or None


def settle(waits: Mapping[str, datetime | None], unread: Collection[str], *, now: datetime | None = None) -> None:
    """Record what one listing of own merge requests saw of their CI, then start or lift the hold.

    *waits* names every merge request the listing saw, with when its head CI started waiting for a first job, or
    ``None`` when a job runs or the CI is unknown; *unread* names those whose CI could not be read at all.
    """
    moment = now or timezone.now()
    held = holding(moment)
    waiting = {url: since for url, since in waits.items() if since is not None and moment - since > SATURATED_AFTER}
    for url, since in waiting.items():
        minutes = int((moment - since).total_seconds() // 60)
        summary = f"CI runners are busy: the CI of {url} has waited {minutes} minutes for its first job"
        _record(SATURATED, url, KnownIssue.Severity.WARNING, f"{summary}; new coding and pushes wait, reviews go on")
    for url in unread:
        summary = f"the CI of {url} could not be read: its wait for a first job is unknown and holds nothing"
        _record(UNREAD, url, KnownIssue.Severity.INFO, summary)
    settled = [f"{SATURATED}:{url}" for url in waits if url not in waiting]
    settled += [f"{UNREAD}:{url}" for url in waits if url not in unread]
    gone = Q(fingerprint__in=settled) | Q(last_seen__lt=moment - SATURATED_AFTER)
    KnownIssue.objects.unresolved().filter(gone, kind__in=(SATURATED, UNREAD)).update(resolved_at=moment)
    _tell_on_change(held, holding(moment), moment)


def _record(kind: str, url: str, severity: str, summary: str) -> None:
    KnownIssue.objects.record_reactive(HealthSignal(f"{kind}:{url}", severity, summary, kind=kind, evidence_url=url))


def _tell_on_change(before: str, after: str, moment: datetime) -> None:
    if bool(before) == bool(after):
        return
    step = "start" if after else "lift"
    text = f"Holding new coding and pushes. {after}." if after else "The CI queue moves again: new pushes go on."
    notify_user_outcome(
        text,
        kind=NotifyKind.INFO,
        idempotency_key=f"ci-queue-hold:{step}:{moment:%Y-%m-%dT%H:%M}",
        audience=NotifyAudience.ADMIN_ESCALATION,
        options=NotifyOptions(factory_wide=True, linkify=False),
    )


__all__ = ["SATURATED", "UNREAD", "ci_queue_denial", "holding", "settle"]
