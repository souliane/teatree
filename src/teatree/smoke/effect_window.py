"""What an effect probe reads against: the moment it judges, and when the running version started serving."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.utils import timezone

from teatree.core.models import Loop
from teatree.core.models.worker_generation import WorkerGeneration

#: The slack a loop gets beyond its cadence before its missing effect is read as missed.
CADENCE_GRACE = timedelta(minutes=30)


@dataclass(frozen=True, slots=True)
class EffectWindow:
    now: datetime
    deployed_at: datetime | None

    @classmethod
    def current(cls) -> "EffectWindow":
        serving = WorkerGeneration.objects.serving()
        if serving is None:
            return cls(timezone.now(), None)
        return cls(timezone.now(), serving.activated_at or serving.started_at)

    def side(self, moment: datetime | None) -> str:
        """Whether *moment* fell before or after the deploy, as the evidence says it."""
        if moment is None:
            return "never"
        stamp = f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
        if moment > self.now:
            return f"{stamp}, after the observation"
        if self.deployed_at is None:
            return stamp
        return f"{stamp}, {'after' if moment >= self.deployed_at else 'before'} the deploy"

    def bounds(self, since: datetime) -> tuple[datetime, datetime]:
        return since, self.now

    def contains(self, moment: datetime | None, *, since: datetime) -> bool:
        start, end = self.bounds(since)
        return moment is not None and start <= moment <= end

    def since(self, name: str, *, default: timedelta) -> datetime:
        """The start of the last window the loop *name* should have acted in: one cadence and its grace back."""
        row = Loop.objects.filter(name=name).first()
        seconds = row.cadence_seconds if row is not None else None
        return self.now - (timedelta(seconds=seconds) if seconds else default) - CADENCE_GRACE
