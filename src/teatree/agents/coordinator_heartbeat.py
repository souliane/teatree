"""Whether the factory's resident coordinator is alive: read from task rows and the worker's live session list."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Max
from django.utils import timezone

from teatree.agents.live_client import LiveClient, LiveOfflineError, WorkerSessionFacts
from teatree.core.coordinator_turn import resident_coordinators
from teatree.core.models import SessionCommand, Task

FRESH_WITHIN = timedelta(minutes=5)


def live_tasks_of(sessions: Iterable[WorkerSessionFacts]) -> frozenset[int]:
    return frozenset(row["task"] for row in sessions)


@dataclass(frozen=True, slots=True)
class CoordinatorHeartbeat:
    generation: int
    seat: Task | None
    queued: Task | None
    beat_at: datetime | None
    last_turn_at: datetime | None
    live_session: bool | None
    read_at: datetime

    @property
    def fresh(self) -> bool:
        return (
            self.seat is not None
            and self.live_session is not False
            and self.beat_at is not None
            and self.read_at - self.beat_at <= FRESH_WITHIN
        )

    @property
    def stale(self) -> bool:
        return self.seat is not None and not self.fresh

    def line(self) -> str:
        if self.seat is None:
            state = f"queued, task {self.queued.pk}" if self.queued is not None else "no seat claimed"
        else:
            beat = f"beat {self.beat_at:%Y-%m-%d %H:%M:%S}" if self.beat_at else "never beat"
            state = f"task {self.seat.pk}, {'fresh' if self.fresh else 'stale'}, {beat}"
        turn = f"{self.last_turn_at:%Y-%m-%d %H:%M:%S}" if self.last_turn_at else "none"
        return f"generation {self.generation}, {state}, last turn: {turn}"


def read_heartbeat(
    overlay: str, *, live_tasks: Collection[int] | None, now: datetime | None = None
) -> CoordinatorHeartbeat:
    """The overlay's resident coordinator as the rows and the worker's *live_tasks* show it now; no row is written.

    ``None`` for *live_tasks* is a worker that did not answer: the beat alone then decides, never a guessed absence.
    """
    residents = resident_coordinators(overlay)
    seat = residents.filter(status=Task.Status.CLAIMED).select_related("ticket").first()
    queued = residents.filter(status=Task.Status.PENDING).first() if seat is None else None
    last_turn = SessionCommand.objects.filter(task__in=residents).aggregate(at=Max("turn_ended_at"))["at"]
    return CoordinatorHeartbeat(
        generation=residents.count(),
        seat=seat,
        queued=queued,
        beat_at=(seat.heartbeat_at or seat.claimed_at) if seat is not None else None,
        last_turn_at=last_turn,
        live_session=None if live_tasks is None else seat is not None and seat.pk in live_tasks,
        read_at=now or timezone.now(),
    )


def heartbeat_now(overlay: str, client: LiveClient | None = None) -> CoordinatorHeartbeat:
    """The heartbeat as the worker's live session list shows it, or the beat alone when no worker answers."""
    try:
        live: frozenset[int] | None = live_tasks_of((client or LiveClient()).sessions())
    except LiveOfflineError:
        live = None
    return read_heartbeat(overlay, live_tasks=live)
