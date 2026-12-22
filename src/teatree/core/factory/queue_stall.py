"""Queued work nobody in its lane has claimed or run for a whole window — the one stall predicate.

``t3 doctor check`` passes every PENDING row and the ``dispatch_gap`` detector passes only
the claimable ones, so the two surfaces share one definition of "no progress", read per
admission lane: a live-lease claim in the lane, or a real attempt on a task of the lane
started inside the window, is progress; a usage-limit park is not. A busy lane never
masks a starving one. A row still parked is not starved by its lane, so it counts only while
nothing in the whole box moves.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import QuerySet

from teatree.core.modelkit.phases import ADMISSION_LANES, CheapClass, PhaseCost
from teatree.core.models import Task, TaskAttempt

DEFAULT_STALL_MINUTES = 30
MAX_STALL_MINUTES = 24 * 60


def stall_minutes() -> int:
    """Bound a configurable floor so an invalid override cannot disable the alarm."""
    try:
        minutes = int(os.environ.get("FACTORY_QUEUE_STALL_MINUTES", str(DEFAULT_STALL_MINUTES)))
    except ValueError:
        return DEFAULT_STALL_MINUTES
    return minutes if 1 <= minutes <= MAX_STALL_MINUTES else DEFAULT_STALL_MINUTES


@dataclass(frozen=True, slots=True)
class QueueStall:
    lane: str
    pending: int
    oldest_pk: int
    oldest_created_at: datetime


def _oldest(rows: QuerySet[Task]) -> tuple[int, datetime] | None:
    return rows.order_by("created_at", "pk").values_list("pk", "created_at").first()


def _moving(cutoff: datetime, *, lane: PhaseCost | CheapClass | None) -> bool:
    """A live-lease claim, or a real attempt started inside the window, in *lane* (the whole box when ``None``)."""
    claims = Task.objects.active_claims()
    attempts = TaskAttempt.objects.filter(started_at__gte=cutoff).excluding_parks()
    if lane is not None:
        claims = claims.in_lane(lane)
        attempts = attempts.filter(task__in=Task.objects.in_lane(lane).values("pk"))
    return claims.exists() or attempts.exists()


def read_queue_stalls(pending: QuerySet[Task], *, now: datetime, minutes: int) -> list[QueueStall]:
    """One stall per lane whose oldest *pending* row is past the window with no progress in that lane."""
    cutoff = now - timedelta(minutes=minutes)
    stalls: list[QueueStall] = []
    for lane in ADMISSION_LANES:
        waiting = pending.in_lane(lane)
        oldest = _oldest(waiting)
        if oldest is None or oldest[1] >= cutoff or _moving(cutoff, lane=lane):
            continue
        if _moving(cutoff, lane=None):
            waiting = waiting.exclude(not_before__gt=now)
            oldest = _oldest(waiting)
            if oldest is None or oldest[1] >= cutoff:
                continue
        stalls.append(
            QueueStall(lane=str(lane), pending=waiting.count(), oldest_pk=oldest[0], oldest_created_at=oldest[1])
        )
    return stalls
