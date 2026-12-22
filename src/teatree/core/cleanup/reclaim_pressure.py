"""How disk pressure scales the reclaim criterion, and when a stalled reclaim is an alarm.

A checkout some other process rewrites more often than the artifact idle window never
becomes dormant by mtime. Age is the wrong authority under pressure precisely because a
``.venv`` is a ``uv sync`` product: rebuilding one costs a re-sync, and nothing else, so
on a box that is out of disk the only thing worth asking is whether somebody is working
in that checkout.

So the criterion decays with measured free space, between two thresholds that already
ship. Below the critical floor it stops applying at all — expressed as ``None`` rather
than a cutoff of "now", because a cutoff races a directory written during the pass.
Liveness is untouched by any of it: :mod:`teatree.core.cleanup.artifact_eviction` still
refuses the whole pass on an unreadable process table, and a checkout a live process is
inside is still never a candidate at any pressure.

Nothing here imports from teatree, so both the loop's freeing handler and core's
health collector can read it without a backwards edge.
"""

#: Consecutive zero-yield passes below the critical floor before the reclaim is
#: reported stalled. Not per-item, so not a setting: at the shipped 30-minute
#: freeing interval it is roughly 90 minutes of a full box freeing nothing.
ZERO_YIELD_ALARM_PASSES = 3
BUILD_NEED_GB = 17.0
DISK_WARN_FREE_GB = 25.0
DISK_CRIT_FREE_GB = 10.0
DISK_FREE_TARGET_GB = 60.0
DISK_INODE_CRIT_FREE_PERCENT = 10.0
ARTIFACT_IDLE_DAYS = 2.0
#: A reclaim cycle started below the free-space target keeps going until free space is this far above it.
DISK_TARGET_MARGIN_GB = 10.0


def effective_disk_floor_gb(configured_gb: float) -> float:
    return max(configured_gb, BUILD_NEED_GB)


def effective_idle_days(
    *,
    free_gb: float | None,
    warn_gb: float | None,
    crit_gb: float | None,
    idle_days: float,
    inodes_short: bool = False,
) -> float | None:
    """The dormancy the evictor should require now — ``None`` when age must not gate at all."""
    if inodes_short:
        return None
    if free_gb is None or warn_gb is None or crit_gb is None:
        return idle_days
    crit_gb = effective_disk_floor_gb(crit_gb)
    if warn_gb <= crit_gb:
        return idle_days
    if free_gb < crit_gb:
        return None
    if free_gb >= warn_gb:
        return idle_days
    return idle_days * (free_gb - crit_gb) / (warn_gb - crit_gb)


def inodes_below_floor(*, free_percent: float | None, crit_percent: float | None) -> bool:
    """True only when a reading PROVES the volume has run short of inodes, whatever its free bytes."""
    return free_percent is not None and crit_percent is not None and free_percent < crit_percent


def below_floor(
    *,
    free_gb: float | None,
    crit_gb: float | None,
    inodes_free_percent: float | None = None,
    inode_crit_percent: float | None = None,
) -> bool:
    """True only when a reading PROVES the disk is under the critical floor, in bytes or in inodes."""
    if inodes_below_floor(free_percent=inodes_free_percent, crit_percent=inode_crit_percent):
        return True
    return free_gb is not None and crit_gb is not None and free_gb < effective_disk_floor_gb(crit_gb)


def below_target(*, free_gb: float | None, target_gb: float | None) -> bool:
    """True only when a reading PROVES free disk is under the target the reclaim keeps."""
    return free_gb is not None and target_gb is not None and free_gb < target_gb


def reclaim_is_stalled(
    *,
    streak: int,
    free_gb: float | None,
    crit_gb: float | None,
    inodes_free_percent: float | None = None,
    inode_crit_percent: float | None = None,
) -> bool:
    """A run of empty passes is only an alarm while the disk is still below the floor.

    Keying on the live free-space reading rather than the streak alone is what
    lets the alarm clear by any route — including one that stops the pass from
    running again, so the streak never resets.
    """
    return streak >= ZERO_YIELD_ALARM_PASSES and below_floor(
        free_gb=free_gb,
        crit_gb=crit_gb,
        inodes_free_percent=inodes_free_percent,
        inode_crit_percent=inode_crit_percent,
    )


__all__ = [
    "BUILD_NEED_GB",
    "DISK_CRIT_FREE_GB",
    "DISK_FREE_TARGET_GB",
    "DISK_INODE_CRIT_FREE_PERCENT",
    "DISK_TARGET_MARGIN_GB",
    "DISK_WARN_FREE_GB",
    "ZERO_YIELD_ALARM_PASSES",
    "below_floor",
    "below_target",
    "effective_disk_floor_gb",
    "effective_idle_days",
    "inodes_below_floor",
    "reclaim_is_stalled",
]
