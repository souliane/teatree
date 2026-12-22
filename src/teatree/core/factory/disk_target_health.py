"""Operational signal for a disk that stays below its free-space target after the reclaim has had its turn.

The critical-floor stall row (``reclaim-stalled:disk``) only speaks below the floor. This one
speaks earlier and more quietly: a WARNING on the health surface, never an owner notice, while
free space is under ``DISK_FREE_TARGET_GB`` and a full reclaim cycle has already
completed. It reads only the marker the reclaim writes, so it does not depend on any one pass completing.
"""

import logging

from teatree.core.cleanup.reclaim_pressure import DISK_FREE_TARGET_GB
from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)


def disk_target_signals() -> SignalCollection:
    try:
        marker = ResourcePressureMarker.load()
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-disk-target", "disk-target health read failed — skipped", exc_info=True)
        return SignalCollection(unread=("disk_target_signals",))
    free_gb = marker.last_disk_free_gb
    if free_gb is None or free_gb >= DISK_FREE_TARGET_GB or marker.last_freed_at is None:
        return SignalCollection()
    reason = f"a full reclaim cycle last completed at {marker.last_freed_at:%Y-%m-%d %H:%M}Z"
    blocked = f"; blocked since {marker.reclaim_blocked_since:%Y-%m-%d %H:%M}Z" if marker.reclaim_blocked_since else ""
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="disk-below-target",
                severity=KnownIssue.Severity.WARNING,
                kind="disk_below_target",
                summary=(
                    f"disk {free_gb:.1f} GB free, target {DISK_FREE_TARGET_GB:.0f} GB: {reason}; "
                    f"last reclaimed {marker.last_reclaimed_gb:.2f} GB; ladder step {marker.disk_reclaim_cursor}, "
                    f"worktree cursor {marker.disk_reclaim_worktree_cursor}{blocked}"
                ),
            ),
        )
    )


__all__ = ["disk_target_signals"]
