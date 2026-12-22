"""Dormant-artifact eviction as its own job, off the disk-CRIT band.

Reclaiming a rebuildable build product loses nothing at any fullness, so there is
no threshold worth having and nothing to gate the pass on but its own cadence. The
alternative — hanging it off ``resource.cleanup_needed`` — would drag the whole
pressure ladder along with it (including the scratch sweep) and inherit its anti-thrash debounce, which downgrades a
throttled CRITICAL to a WARN that frees nothing.

The cadence field is :attr:`ResourcePressureMarker.last_artifact_sweep_at`, written
by the mechanical action once a pass actually runs and read only here. Keeping it
distinct from ``last_freed_at`` is what stops a loss-free sweep from rate-limiting
the destructive ladder; keeping the action as its sole writer is what makes a signal
nothing acted on re-fire rather than silently consume its window.
"""

from dataclasses import dataclass

from django.utils import timezone

from teatree.core.cleanup.reclaim_pressure import (
    ARTIFACT_IDLE_DAYS,
    DISK_CRIT_FREE_GB,
    DISK_INODE_CRIT_FREE_PERCENT,
    below_floor,
)
from teatree.loop.scanners.base import ScanSignal


@dataclass(slots=True)
class ArtifactEvictionScanner:
    """Invite a dormant-artifact sweep once per ``cadence_minutes`` — never threshold-gated.

    Never threshold-gated is not the same as pressure-blind: the free-space reading rides the
    payload so the sweep can DECAY its retention window, which only ever widens the
    candidate set. Nothing here decides whether the pass runs.
    """

    cadence_minutes: int = 30
    name: str = "artifact_eviction"

    def scan(self) -> list[ScanSignal]:
        from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

        marker = ResourcePressureMarker.load()
        if self._cadence_blocks(marker):
            return []
        return [
            ScanSignal(
                kind="resource.artifacts_reclaimable",
                summary=f"sweeping checkouts for artifacts idle over {ARTIFACT_IDLE_DAYS:.1f}d",
                payload={
                    "free_gb": getattr(marker, "last_disk_free_gb", None),
                    "inodes_free_percent": getattr(marker, "last_disk_inodes_free_percent", None),
                },
            )
        ]

    def _cadence_blocks(self, marker: object) -> bool:
        last_sweep = getattr(marker, "last_artifact_sweep_at", None)
        if last_sweep is None:
            return False
        cadence = self.cadence_minutes
        if below_floor(
            free_gb=getattr(marker, "last_disk_free_gb", None),
            crit_gb=DISK_CRIT_FREE_GB,
            inodes_free_percent=getattr(marker, "last_disk_inodes_free_percent", None),
            inode_crit_percent=DISK_INODE_CRIT_FREE_PERCENT,
        ):
            cadence = min(cadence, 5)
        return (timezone.now() - last_sweep).total_seconds() / 60.0 < cadence


__all__ = ["ArtifactEvictionScanner"]
