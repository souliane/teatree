"""Cgroup-v2 memory accounting, and the SCOPE a memory reading is valid in.

:mod:`teatree.utils.ram_probe` answers "how much memory is available to this process".
This module answers the question that has to be settled before that number may be
compared against anything absolute: *whose* memory — the box's, or one small sidecar's?

A reading taken in a small capped container can never rise above the box-wide watermarks in
:mod:`teatree.core.admission_governor`, so compared unscoped it would deny every dispatch
made there. And cgroup-v2's ``memory.current`` CHARGES page cache, which the kernel hands straight back
under pressure, so ``memory.max - memory.current`` under-reports by however much cache
is held. ``MemAvailable`` credits exactly that cache host-side;
the cgroup arm does the same, from one reader both consumers share.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from teatree.utils.ram_probe import cgroup_file, cgroup_v1_memory_mib, cgroup_v2_memory_mib, host_available_ram_mib

_MIB_PER_GIB = 1024
_BYTES_PER_MIB = 1024 * 1024

#: The cgroup ceiling below which a container cannot host an agent workload at all, so a
#: reading taken inside one describes that container and never the box. Same default and
#: same env override as ``t3 doctor``'s worker-cap FAIL, which is where the floor is
#: stated to operators — one number, so the guard and the scope test cannot disagree.
DEFAULT_AGENT_WORKLOAD_FLOOR_GIB = 4
AGENT_WORKLOAD_FLOOR_ENV = "FACTORY_WORKER_MEMORY_FLOOR_GIB"

#: ``memory.stat`` keys the kernel reclaims on demand, mirroring what ``MemAvailable``
#: credits host-side. Deliberately not ``file``: active file pages come back only under
#: real pressure, and crediting them would overstate headroom.
_RECLAIMABLE_STAT_KEYS = frozenset({"inactive_file", "slab_reclaimable"})


def agent_workload_floor_gib(raw: str | None) -> int:
    """Parse *raw* into the floor in whole GiB; the default on absent/garbage/non-positive.

    Pure — the caller reads :data:`AGENT_WORKLOAD_FLOOR_ENV` — so an operator typo
    falls back to a real floor instead of silently disabling one.
    """
    if raw is None:
        return DEFAULT_AGENT_WORKLOAD_FLOOR_GIB
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_AGENT_WORKLOAD_FLOOR_GIB
    return value if value > 0 else DEFAULT_AGENT_WORKLOAD_FLOOR_GIB


def cgroup_v2_reclaimable_bytes(stat_path: Path | None = None) -> int:
    """Reclaimable page cache + slab charged to a cgroup, in bytes; ``0`` when unreadable.

    *stat_path* is the ``memory.stat`` of a cgroup other than this process's own (a binding
    ancestor); by default it is this process's own.

    ``0`` on any failure keeps the uncorrected arithmetic rather than crediting memory
    nobody measured — under-reporting headroom is the safe direction.
    """
    try:
        stat = read_cgroup_memory_stat(stat_path)
    except OSError:
        return 0
    return sum(stat.get(key, 0) for key in _RECLAIMABLE_STAT_KEYS)


def cgroup_v2_reclaimable_mib() -> int:
    """Reclaimable page cache + slab charged to this cgroup, in whole MiB; ``0`` when unreadable."""
    return cgroup_v2_reclaimable_bytes() // _BYTES_PER_MIB


def read_cgroup_memory_stat(stat_path: Path | None = None) -> dict[str, int]:
    raw = (stat_path or cgroup_file("memory.stat")).read_text(encoding="utf-8")
    values: dict[str, int] = {}
    for line in raw.splitlines():
        key, _, value = line.partition(" ")
        stripped = value.strip()
        if stripped.isdigit():
            values[key] = values.get(key, 0) + int(stripped)
    return values


MEMORY_EVENTS = "memory.events"


def read_cgroup_memory_events(events_path: Path | None = None) -> dict[str, int]:
    """The counters of the events file, which has the flat keyed format of ``memory.stat``."""
    return read_cgroup_memory_stat(events_path or cgroup_file(MEMORY_EVENTS))


def cgroup_v2_oom_kills() -> int | None:
    """The cgroup-v2 ``oom_kill`` counter, or ``None`` when it cannot be read."""
    try:
        return read_cgroup_memory_events().get("oom_kill")
    except OSError:
        return None


def cgroup_headroom_mib() -> int | None:
    """What this cgroup can still allocate, in whole MiB; ``None`` when it has no cap.

    ``memory.max - (memory.current - reclaimable)`` — the cgroup mirror of the host's
    ``MemAvailable``. Without the correction a day of ``-n auto`` suites leaves
    ``memory.current`` sitting near ``memory.max`` as pure page cache, and every reader
    of this number concludes the box is full.
    """
    return _cgroup_cap_and_headroom_mib()[1]


def cgroup_memory_probe_inert() -> bool:
    """Whether the host silently lost a cgroup RAM floor while host RAM still reads.

    An explicit ``max`` or v1 unlimited sentinel is an uncapped cgroup, not a
    broken probe. A numeric cap with unreadable usage is broken: the host's
    ``MemAvailable`` may still succeed, masking a worker OOM ceiling.
    """
    for version, controller, limit_name, current_name in (
        (2, "", "memory.max", "memory.current"),
        (1, "memory", "memory.limit_in_bytes", "memory.usage_in_bytes"),
    ):
        try:
            limit = cgroup_file(limit_name, version=version, controller=controller).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        return _cgroup_memory_cap_invalid(version, controller, limit, current_name)
    return True


def _cgroup_memory_cap_invalid(version: int, controller: str, limit: str, current_name: str) -> bool:
    if limit == "max" or (version == 1 and limit.isdecimal() and int(limit) >= 1 << 60):
        return False
    if not limit.isdecimal():
        return True
    try:
        current = cgroup_file(current_name, version=version, controller=controller).read_text(encoding="utf-8").strip()
    except OSError:
        return True
    return not current.isdecimal()


def _cgroup_cap_and_headroom_mib(*, trace: dict[str, int | str] | None = None) -> tuple[int | None, int | None]:
    """This cgroup's ``memory.max`` and its remaining headroom, both in whole MiB.

    Read together because :func:`read_ram_headroom` needs both, and a second read of
    ``memory.max`` would let the cap and the headroom describe different instants.
    """
    limit_mib = cgroup_v2_memory_mib("memory.max", trace=trace)
    current_mib = cgroup_v2_memory_mib("memory.current", trace=trace)
    if limit_mib is None:
        v1_limit = cgroup_v1_memory_mib("memory.limit_in_bytes", trace=trace)
        if v1_limit is not None:
            v1_current = cgroup_v1_memory_mib("memory.usage_in_bytes", trace=trace)
            if trace is not None:
                trace.pop("memory.max", None)
                trace.pop("memory.current", None)
            return v1_limit, max(0, v1_limit - v1_current) if v1_current is not None else None
        if trace is not None and trace.get("memory.limit_in_bytes") == "no cap":
            trace.pop("memory.max", None)
            trace.pop("memory.current", None)
    if limit_mib is None or current_mib is None:
        return limit_mib, None
    return limit_mib, max(0, limit_mib - max(0, current_mib - cgroup_v2_reclaimable_mib()))


@dataclass(frozen=True, slots=True)
class RamHeadroom:
    """Available RAM, carrying both the cgroup cap it was measured against and its box-scoped half.

    The combined number alone is unjudgeable: identical arithmetic in a 2 GiB sidecar and on
    the uncapped host produce readings an absolute watermark cannot tell apart. The host
    component is kept beside it because that one IS box-scoped at any cap — ``/proc/meminfo``
    inside a container reports the host — so an out-of-scope reading has an answer to fall
    back on rather than nothing at all.
    """

    available_mib: int | None
    cgroup_limit_mib: int | None
    host_available_mib: int | None
    cgroup_headroom_mib: int | None = None

    @property
    def binding_scope(self) -> Literal["cgroup", "host"]:
        """Which scope :attr:`box_watermark_mib` reads; a tie goes to the host."""
        available = self.available_mib
        if self.cgroup_is_box_scoped and available is not None:
            return "cgroup" if self.host_available_mib is None or available < self.host_available_mib else "host"
        return "host"

    @property
    def cgroup_is_box_scoped(self) -> bool:
        """Whether this cgroup is large enough that its own arithmetic describes the BOX.

        The single home of the scope test, so a consumer asking WHICH scope answered cannot
        drift from :attr:`box_watermark_mib`, which asks the same question. An
        uncapped cgroup has no scope to judge and answers ``False``.
        """
        if self.cgroup_limit_mib is None:
            return False
        floor_mib = agent_workload_floor_gib(os.environ.get(AGENT_WORKLOAD_FLOOR_ENV)) * _MIB_PER_GIB
        return self.cgroup_limit_mib >= floor_mib

    @property
    def box_watermark_mib(self) -> int | None:
        """The reading box-wide watermarks may judge; ``None`` is UNKNOWN, which never brakes.

        A cgroup too small to host an agent workload describes that container and never the
        box, so its arithmetic is dropped and the host component answers alone. ``None``
        survives only when nothing box-scoped was readable — never as the verdict on a scope,
        which is the permanent brake a fixed cap could never release.
        """
        if self.cgroup_limit_mib is not None and not self.cgroup_is_box_scoped:
            return self.host_available_mib
        return self.available_mib

    @property
    def box_watermark_cap_gb(self) -> float | None:
        """The cgroup ceiling :attr:`box_watermark_mib` is bounded by, in GiB, or ``None``.

        ``None`` for an uncapped cgroup AND for an out-of-scope one: the watermark then came
        from the host, so that cap bounds nothing the box-wide floors judge and naming it
        would diagnose the wrong container.
        """
        if not self.cgroup_is_box_scoped or self.cgroup_limit_mib is None:
            return None
        return self.cgroup_limit_mib / _MIB_PER_GIB


def read_ram_headroom(*, trace: dict[str, int | str] | None = None) -> RamHeadroom:
    """RAM available to THIS process — the minimum of every scope that can answer.

    ``/proc/meminfo`` inside a container reports the HOST's memory, so a capped worker
    would otherwise size work against headroom it may not touch. Both components survive
    onto the struct: ``min()`` is what THIS process may allocate, and collapsing to it
    before the scope test threw away the only figure a sidecar could still be judged on.

    ``None`` (nothing readable) stays a different answer from ``0`` (readable, nothing
    left): a caller falls back on the first and tightens on the second.
    """
    limit_mib, headroom_mib = _cgroup_cap_and_headroom_mib(trace=trace)
    host = host_available_ram_mib(trace=trace)
    host_mib = host if host > 0 else None
    candidates = [mib for mib in (host_mib, headroom_mib) if mib is not None]
    return RamHeadroom(
        available_mib=min(candidates) if candidates else None,
        cgroup_limit_mib=limit_mib,
        host_available_mib=host_mib,
        cgroup_headroom_mib=headroom_mib,
    )


__all__ = [
    "AGENT_WORKLOAD_FLOOR_ENV",
    "DEFAULT_AGENT_WORKLOAD_FLOOR_GIB",
    "RamHeadroom",
    "agent_workload_floor_gib",
    "cgroup_headroom_mib",
    "cgroup_memory_probe_inert",
    "cgroup_v2_oom_kills",
    "cgroup_v2_reclaimable_bytes",
    "cgroup_v2_reclaimable_mib",
    "read_cgroup_memory_stat",
    "read_ram_headroom",
]
