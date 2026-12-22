"""Teatree-controlled disk/RAM pressure scanner — auto-free before OOM/full-disk.

A global (``overlay=""``) cadence-gated
scanner backed by a singleton :class:`ResourcePressureMarker`. It *measures*
absolute free resources every cadence window, classifies a pressure level,
and emits ``resource.*`` signals; a paired mechanical handler
(``free_resources``) does the actual freeing.

ABSOLUTE BYTES, NEVER PERCENT. Disk is measured as ``os.statvfs("/").f_bavail
* f_frsize`` (true free bytes) — a percent-of-nominal-total would misread a
shared container volume (a 460 G nominal total with 7 G free reads as "69 %
full = fine" and the scanner never fires). RAM is ``/proc/meminfo``'s
``MemAvailable``, the kernel's own estimate of what it can hand out without
swapping. The machine figure is then floored by this process's own cgroup
headroom, because a capped container OOMs at its own ceiling while the host
still looks roomy.

A PROBE THAT CANNOT ANSWER SAYS SO, ON BOTH RESOURCES. A RAM reader that returns ``None``
makes the caller silently skip the whole RAM ladder — a scanner reporting "0 signals" on a
nearly full box, indistinguishable from a healthy one. Disk has the same shape when the
probe path moves off ``/``: ``worktree_root()`` is a pure resolver that never touches the
filesystem, so it routinely names a path that does not exist. Both halves fall back where
a fallback exists (disk walks the worktree root's ANCESTORS, which sit on the volume that
was meant, before ``/``) and emit ``resource.probe_inert`` when nothing can answer. A
reading that had to come from ``/`` after all emits ``resource.probe_degraded``: it is a
real number about the wrong volume. An unreadable resource is still treated as *unbounded*
free (never 0 GB) for the thresholds, so "can't tell" never fires a freeing pass either —
but it is never SILENT about it.

Decision ladder per tick. L0 OBSERVE — both resources above WARN and both readable: measure +
upsert marker, emit nothing (silent tick). L1 WARN — disk OR ram in the WARN band: advisory
``resource.pressure_warn`` to the statusline, no freeing. L2 CRITICAL — disk OR ram below the
CRIT threshold AND the freeing rate-limit has elapsed: ``resource.cleanup_needed`` to the
mechanical handler (allow-list cache purge, docker reclaim, dormant-venv eviction, the
proven-done worktree sweep, idle-container stop — each losing nothing that is not rebuilt on
demand).

Every action is best-effort: a measurement or freeing failure logs and
returns rather than crashing the tick.
"""

import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.config import worktree_root
from teatree.core.cleanup.reclaim_pressure import (
    DISK_CRIT_FREE_GB,
    DISK_FREE_TARGET_GB,
    DISK_INODE_CRIT_FREE_PERCENT,
    DISK_TARGET_MARGIN_GB,
    DISK_WARN_FREE_GB,
    below_floor,
    below_target,
    effective_disk_floor_gb,
    inodes_below_floor,
)
from teatree.core.factory.report import ReportKind, clear, report
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.utils.disk_probe import inodes_free_percent
from teatree.utils.ram_probe import linux_mem_available_kb
from teatree.utils.ram_scope import cgroup_headroom_mib, cgroup_memory_probe_inert

if TYPE_CHECKING:
    from teatree.core.factory.health_signal import HealthSignal
    from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

logger = logging.getLogger(__name__)

_GIB = 1024 * 1024 * 1024
RAM_WARN_AVAIL_GB = 3.0
RAM_CRIT_AVAIL_GB = 1.5
_RAM_INERT_REASON = "/proc/meminfo unreadable and no cgroup memory limit"


@dataclass(frozen=True, slots=True)
class ResourceReading:
    """One absolute-bytes snapshot of free disk + reclaimable RAM.

    ``None`` is "this host could not be asked", which is a different answer from
    a low number and must never be compared against a threshold as if it were one
    — the ``*_ladder_gb`` properties resolve it to unbounded free instead.
    """

    disk_free_gb: float | None
    ram_avail_gb: float | None
    #: The candidates in probe order and the path that answered.
    disk_probed_paths: tuple[str, ...] = ()
    disk_answered_by: str = ""
    disk_reserved_gb: float | None = None
    cgroup_probe_inert: bool = False
    disk_inodes_free_percent: float | None = None
    disk_notice: "HealthSignal | None" = None

    @property
    def disk_ladder_gb(self) -> float:
        return self.disk_free_gb if self.disk_free_gb is not None else float("inf")

    @property
    def ram_ladder_gb(self) -> float:
        return self.ram_avail_gb if self.ram_avail_gb is not None else float("inf")

    @property
    def disk_probe_inert(self) -> bool:
        return self.disk_free_gb is None

    @property
    def disk_probe_degraded(self) -> bool:
        """True iff only the filesystem root answered, on a host that meant a different volume.

        The reading is then about the container's own rootfs rather than the volume the
        checkouts fill — the 384.0-vs-42.3 GB misread this scanner exists to remove. It is
        a real number, so it is used; but it is not the number that was asked for.
        """
        return self.disk_free_gb is not None and self.disk_answered_by == "/" and self.disk_probed_paths[:1] != ("/",)

    @property
    def ram_probe_inert(self) -> bool:
        return self.ram_avail_gb is None

    def inert_signals(self) -> list[ScanSignal]:
        """One signal per probe that could not answer, or answered about the wrong volume."""
        signals: list[ScanSignal] = []
        if self.disk_notice is not None:
            signals.append(self._disk_notice_signal(self.disk_notice))
        if self.ram_probe_inert:
            signals.append(self._ram_probe_inert_signal())
        if self.cgroup_probe_inert:
            signals.append(
                ScanSignal(
                    kind="resource.probe_inert",
                    summary="cgroup RAM probe INERT — worker memory cap/usage unreadable; host RAM may hide OOM risk",
                    payload={
                        "resource": "cgroup",
                        "level": "inert",
                        "reason": "memory cap or usage unreadable (an explicit unlimited cap is not inert)",
                    },
                )
            )
        return signals

    def _disk_notice_signal(self, notice: "HealthSignal") -> ScanSignal:
        level = "degraded" if self.disk_probe_degraded else "inert"
        payload: SignalPayload = {
            "resource": "disk",
            "level": level,
            "reason": notice.summary,
            "fingerprint": notice.fingerprint,
        }
        if self.disk_probe_degraded:
            payload.update(free_gb=self.disk_ladder_gb, answered_by=self.disk_answered_by)
        return ScanSignal(kind=f"resource.probe_{level}", summary=notice.summary, payload=payload)

    @staticmethod
    def _ram_probe_inert_signal() -> ScanSignal:
        """Say the RAM ladder is not protecting this host, so it reads differently from a healthy one."""
        return ScanSignal(
            kind="resource.probe_inert",
            summary=f"ram probe INERT — {_RAM_INERT_REASON}; the RAM ladder is not guarding this host",
            payload={"resource": "ram", "level": "inert", "reason": _RAM_INERT_REASON},
        )


def read_disk_free_gb(path: str) -> float | None:
    """Absolute free disk space in GB via ``os.statvfs`` (never percent).

    ``f_bavail`` is the blocks available to a non-privileged process;
    multiplied by ``f_frsize`` (fragment size) it is the true allocatable
    free-byte count, NOT a fraction of the (misleading on APFS) nominal
    container total. Returns ``None`` on any OS error so the caller treats
    the measurement as unavailable rather than crashing the tick.

    THE PATH IS NOT ``/`` FOR A REASON, which is why it has no default. The loop runs
    inside a container whose ``/`` is the Docker VM's own virtual disk, not the host
    volume the checkout pool fills. Reading it there would classify a nearly-full host
    as healthy. :func:`_probe_disk_stat` therefore probes the worktree root, which is a
    host-backed bind mount there. A ``"/"`` default would let a caller miss that, so the
    parameter is REQUIRED — the caller states which volume it means.
    """
    return None if (stat := _read_disk_stat(path)) is None else _disk_free_gb(stat)


def read_disk_reserved_gb(path: str) -> float | None:
    return None if (stat := _read_disk_stat(path)) is None else _disk_reserved_gb(stat)


def _disk_free_gb(stat: os.statvfs_result) -> float:
    return stat.f_bavail * stat.f_frsize / _GIB


def _disk_reserved_gb(stat: os.statvfs_result) -> float:
    return max(stat.f_bfree - stat.f_bavail, 0) * stat.f_frsize / _GIB


def _read_disk_stat(path: str) -> os.statvfs_result | None:
    try:
        return os.statvfs(path)
    except OSError:
        return None


def read_ram_avail_gb() -> float | None:
    """Absolute reclaimable RAM in GB — the tightest scope that can answer.

    Two scopes can each run out independently, so the honest figure is whichever
    binds first: the machine (``/proc/meminfo`` ``MemAvailable``) and this process's own
    cgroup. A capped worker can be OOM-killed while the host still
    reports free memory. Mirrors :func:`ram_scope.read_ram_headroom`, which the
    sibling intake scanner in this same mini-loop already reasons in — and shares its
    cgroup reader outright, so the two cannot drift.

    ``None`` means no scope could answer — the caller reports the RAM ladder INERT
    rather than skipping it silently.
    """
    available_kb = linux_mem_available_kb()
    machine_gb = None if available_kb is None else available_kb * 1024 / _GIB
    readings = [gb for gb in (machine_gb, _read_cgroup_headroom_gb()) if gb is not None]
    if not readings:
        logger.warning("resource_pressure: %s — the RAM ladder is inert", _RAM_INERT_REASON)
        return None
    return min(readings)


def _read_cgroup_headroom_gb() -> float | None:
    """What this process's cgroup can still allocate — the scope a container OOMs in.

    Delegated to :func:`~teatree.utils.ram_scope.cgroup_headroom_mib` so this reader and
    the admission governor's cannot drift on what "available" means: both credit the
    reclaimable page cache ``memory.current`` charges, exactly as ``MemAvailable`` does
    on the machine arm above.
    """
    headroom_mib = cgroup_headroom_mib()
    return None if headroom_mib is None else headroom_mib / 1024


def measure_resources() -> ResourceReading:
    """Read both resources, recording an unmeasurable one as ``None``."""
    paths = _disk_probe_paths()
    stat, answered_by = _probe_disk_stat(paths)
    reading = ResourceReading(
        disk_free_gb=None if stat is None else _disk_free_gb(stat),
        ram_avail_gb=read_ram_avail_gb(),
        disk_probed_paths=paths,
        disk_answered_by=answered_by,
        disk_reserved_gb=None if stat is None else _disk_reserved_gb(stat),
        cgroup_probe_inert=cgroup_memory_probe_inert(),
        disk_inodes_free_percent=None if stat is None else inodes_free_percent(stat),
    )
    if reading.disk_probe_inert or reading.disk_probe_degraded:
        return replace(reading, disk_notice=report(ReportKind.DISK_UNMEASURED, subject=paths[0]))
    clear(ReportKind.DISK_UNMEASURED, subject=paths[0])
    return reading


def _probe_disk_stat(paths: tuple[str, ...]) -> tuple[os.statvfs_result | None, str]:
    for path in paths:
        try:
            return os.statvfs(path), path
        except FileNotFoundError:
            continue
        except OSError:
            break
    return None, ""


def _disk_probe_paths() -> tuple[str, ...]:
    """The volume whose exhaustion is the incident, then each ancestor of it, ending at ``/``.

    Derived, never configured: the worktree root already names where the checkouts live,
    so a ``disk_probe_path`` setting would be surface paid at every call site to express a
    value the code knows. A venue that cannot resolve it (a pre-Django caller, no
    registered overlay) probes ``/`` alone rather than losing the reading.

    Walking the ANCESTORS is what keeps the fallback on the right volume.
    :func:`teatree.config.worktree_root` is a pure resolver that never touches the
    filesystem, so it routinely names a path nothing has created yet — the half that
    actually happens — and a ladder of ``(root, "/")`` then answers from ``/``, which
    inside the worker container is the Docker VM's own disk. Its parents — ``~/workspace/t3-workspaces``, then ``~`` —
    exist and sit on the volume that was meant, in both venues. The ladder moves past missing
    paths and stops on a read error. A reading from ``/`` for a different volume is degraded.
    """
    try:
        root = Path(worktree_root())
    except Exception:
        logger.exception("resource_pressure: worktree root unresolvable — measuring / instead")
        return ("/",)
    return tuple(dict.fromkeys([*(str(path) for path in (root, *root.parents)), "/"]))


def _track_consecutive_critical(*, marker: "ResourcePressureMarker", ram_crit: bool) -> None:
    """Increment (on CRITICAL RAM) or reset the sustained-CRITICAL counter."""
    current = getattr(marker, "consecutive_critical", 0) or 0
    new_value = current + 1 if ram_crit else 0
    if new_value == current:
        return
    try:
        marker.consecutive_critical = new_value
        marker.save(update_fields=["consecutive_critical"])
    except Exception:
        logger.exception("resource_pressure: failed to update consecutive_critical")


@dataclass(slots=True)
class ResourcePressureScanner:
    """Measure free disk + reclaimable RAM and emit ``resource.*`` signals.

    Thresholds are the absolute-GB constants above and in
    :mod:`teatree.core.cleanup.reclaim_pressure`. ``cadence_minutes`` gates how often the
    scanner re-measures (decoupled from the loop tick cadence so a sub-minute
    tick doesn't re-read ``/proc``). ``min_free_interval_minutes`` is the
    anti-thrash gap between *freeing* passes — measurement still runs every
    cadence window, only ``resource.cleanup_needed`` is rate-limited. The scanner
    only emits the signal that *invites* freeing; the mechanical handler does the freeing.
    """

    cadence_minutes: int = 5
    min_free_interval_minutes: int = 30
    name: str = "resource_pressure"

    def scan(self) -> list[ScanSignal]:
        from teatree.core.models.resource_pressure_marker import ResourcePressureMarker

        marker = ResourcePressureMarker.load()
        if self._cadence_blocks(marker):
            return []
        reading = measure_resources()
        try:
            marker.record_measurement(
                disk_free_gb=reading.disk_free_gb,
                ram_avail_gb=reading.ram_avail_gb,
                disk_inodes_free_percent=reading.disk_inodes_free_percent,
            )
        except Exception:
            logger.exception("resource_pressure: failed to persist measurement")
        return self._classify(reading=reading, marker=marker)

    def _cadence_blocks(self, marker: object) -> bool:
        """True iff the measurement cadence has not yet elapsed since ``last_run_at``."""
        last_run = getattr(marker, "last_run_at", None)
        if last_run is None:
            return False
        elapsed_minutes = (timezone.now() - last_run).total_seconds() / 60.0
        return elapsed_minutes < self.cadence_minutes

    def _classify(self, *, reading: ResourceReading, marker: "ResourcePressureMarker") -> list[ScanSignal]:
        inert = reading.inert_signals()
        disk_crit = below_floor(
            free_gb=reading.disk_free_gb,
            crit_gb=DISK_CRIT_FREE_GB,
            inodes_free_percent=reading.disk_inodes_free_percent,
            inode_crit_percent=DISK_INODE_CRIT_FREE_PERCENT,
        )
        if disk_crit and getattr(marker, "reclaim_blocked_since", None) is not None:
            reclaimed = getattr(marker, "last_reclaimed_gb", 0.0) or 0.0
            reserved = (
                f"{reading.disk_reserved_gb:.1f} GB reserved"
                if reading.disk_reserved_gb is not None
                else "reserved space unmeasured"
            )
            inert.append(
                ScanSignal(
                    kind="resource.reclaim_blocked",
                    summary=(
                        f"disk {reading.disk_ladder_gb:.1f} GB free{self._inodes_clause(reading)}; {reserved}; "
                        f"last reclaimed {reclaimed:.2f} GB"
                    ),
                    payload={
                        "resource": "disk",
                        "free_gb": reading.disk_ladder_gb,
                        "inodes_free_percent": reading.disk_inodes_free_percent,
                        "reserved_gb": reading.disk_reserved_gb,
                        "last_reclaimed_gb": reclaimed,
                    },
                )
            )
        ram_crit = reading.ram_ladder_gb < RAM_CRIT_AVAIL_GB
        _track_consecutive_critical(marker=marker, ram_crit=ram_crit)
        if disk_crit or ram_crit:
            critical = self._critical_signals(
                reading=reading,
                marker=marker,
                disk_crit=disk_crit,
                ram_crit=ram_crit,
            )
            return inert + critical
        if self._below_target(reading=reading, marker=marker) and not self._free_rate_limited(marker):
            inert.append(self._cleanup_needed_signal(resource="disk", reading=reading, marker=marker, level="target"))
        disk_warn = reading.disk_ladder_gb < DISK_WARN_FREE_GB
        ram_warn = reading.ram_ladder_gb < RAM_WARN_AVAIL_GB
        if disk_warn or ram_warn:
            return inert + self._warn_signals(reading=reading, disk_warn=disk_warn, ram_warn=ram_warn)
        return inert

    @staticmethod
    def _below_target(*, reading: ResourceReading, marker: "ResourcePressureMarker") -> bool:
        """Below the free-space target, or inside its margin while a reclaim cycle is still part-way."""
        if reading.disk_free_gb is None:
            return False
        if below_target(free_gb=reading.disk_free_gb, target_gb=DISK_FREE_TARGET_GB):
            return True
        mid_cycle = bool(marker.disk_reclaim_cursor or marker.disk_reclaim_worktree_cursor)
        return mid_cycle and reading.disk_free_gb < DISK_FREE_TARGET_GB + DISK_TARGET_MARGIN_GB

    @staticmethod
    def _warn_signals(*, reading: ResourceReading, disk_warn: bool, ram_warn: bool) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        if disk_warn:
            signals.append(
                ScanSignal(
                    kind="resource.pressure_warn",
                    summary=f"disk {reading.disk_ladder_gb:.1f} GB free (warn < {DISK_WARN_FREE_GB:.0f} GB)",
                    payload={"resource": "disk", "free_gb": reading.disk_ladder_gb, "level": "warn"},
                ),
            )
        if ram_warn:
            signals.append(
                ScanSignal(
                    kind="resource.pressure_warn",
                    summary=f"ram {reading.ram_ladder_gb:.1f} GB avail (warn < {RAM_WARN_AVAIL_GB:.0f} GB)",
                    payload={"resource": "ram", "avail_gb": reading.ram_ladder_gb, "level": "warn"},
                ),
            )
        return signals

    def _critical_signals(
        self,
        *,
        reading: ResourceReading,
        marker: object,
        disk_crit: bool,
        ram_crit: bool,
    ) -> list[ScanSignal]:
        if self._free_rate_limited(marker):
            # Surface the CRITICAL band even when the freeing pass is throttled,
            # so the user sees the pressure without a second purge being kicked off.
            return self._warn_signals(
                reading=reading,
                disk_warn=disk_crit,
                ram_warn=ram_crit,
            )
        signals: list[ScanSignal] = []
        if disk_crit:
            signals.append(self._cleanup_needed_signal(resource="disk", reading=reading, marker=marker))
        if ram_crit:
            signals.append(self._cleanup_needed_signal(resource="ram", reading=reading, marker=marker))
        return signals

    def _free_rate_limited(self, marker: object) -> bool:
        """True iff a freeing pass ran within ``min_free_interval_minutes`` (anti-thrash)."""
        last_freed = getattr(marker, "last_freed_at", None)
        if last_freed is None:
            return False
        elapsed_minutes = (timezone.now() - last_freed).total_seconds() / 60.0
        return elapsed_minutes < self.min_free_interval_minutes

    @staticmethod
    def _inodes_clause(reading: ResourceReading) -> str:
        """Names the inode shortage when it is what put the volume under its floor, else nothing."""
        if not inodes_below_floor(
            free_percent=reading.disk_inodes_free_percent, crit_percent=DISK_INODE_CRIT_FREE_PERCENT
        ):
            return ""
        return f", {reading.disk_inodes_free_percent:.1f}% inodes free (< {DISK_INODE_CRIT_FREE_PERCENT:.0f}%)"

    def _cleanup_needed_signal(
        self, *, resource: str, reading: ResourceReading, marker: object, level: str = "critical"
    ) -> ScanSignal:
        free_gb = reading.disk_ladder_gb if resource == "disk" else reading.ram_ladder_gb
        crit_gb = effective_disk_floor_gb(DISK_CRIT_FREE_GB) if resource == "disk" else RAM_CRIT_AVAIL_GB
        inodes = self._inodes_clause(reading) if resource == "disk" else ""
        summary = (
            f"disk {free_gb:.1f} GB free (target {DISK_FREE_TARGET_GB:.0f} GB) — freeing"
            if level == "target"
            else f"{resource} CRITICAL: {free_gb:.1f} GB (< {crit_gb:.1f} GB){inodes} — freeing"
        )
        return ScanSignal(
            kind="resource.cleanup_needed",
            summary=summary,
            payload={
                "resource": resource,
                "free_gb": free_gb,
                "level": level,
                "inodes_free_percent": reading.disk_inodes_free_percent,
                "consecutive_critical": getattr(marker, "consecutive_critical", 0) or 0,
            },
        )


__all__ = [
    "ResourcePressureScanner",
    "ResourceReading",
    "read_disk_free_gb",
    "read_ram_avail_gb",
]
