"""What each recent deploy cost the work in flight: how long the drained generation took no new work, and runs cut."""

import datetime as dt
from dataclasses import dataclass

from django.db.models import Count, Q
from django.utils import timezone

from teatree.core.models import TaskAttempt, WorkerGeneration
from teatree.core.models.usage_window_state import DEPLOY_CHECKPOINT_PARK_PREFIX
from teatree.generation import short_sha

RECENT_DEPLOYS = 5


@dataclass(frozen=True, slots=True)
class DeployRow:
    generation: str
    drain_started: dt.datetime
    draining: bool
    closed_minutes: int
    runs_cut: int


@dataclass(frozen=True, slots=True)
class DeploysView:
    deploys: tuple[DeployRow, ...]
    error: str = ""

    @classmethod
    def degraded(cls, error: str) -> "DeploysView":
        return cls((), error)


def build_deploys_view() -> DeploysView:
    now = timezone.now()
    drained = WorkerGeneration.objects.filter(drain_requested_at__isnull=False).order_by("-drain_requested_at", "-pk")
    windows = {
        str(generation.pk): (generation, window)
        for generation in drained[:RECENT_DEPLOYS]
        if (window := generation.drain_window(now)) is not None
    }
    cut = (
        TaskAttempt.objects.filter(error__startswith=DEPLOY_CHECKPOINT_PARK_PREFIX).aggregate(
            **{pk: Count("pk", filter=Q(ended_at__range=window)) for pk, (_, window) in windows.items()}
        )
        if windows
        else {}
    )
    return DeploysView(
        tuple(
            DeployRow(
                short_sha(generation.sha),
                start,
                generation.state == WorkerGeneration.State.DRAINING,
                int((end - start).total_seconds() // 60),
                cut[pk],
            )
            for pk, (generation, (start, end)) in windows.items()
        )
    )
