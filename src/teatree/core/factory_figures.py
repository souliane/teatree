"""The figures a colleague's status line shows, built once from the worker's own admission reading.

The worker publishes them as one row (:class:`teatree.core.models.FactoryFigures`); the MCP tool ``factory_figures`` and
``t3 worker status --json`` both read that row, so every reader shows the same numbers. A figure whose input cannot be
read is ``None`` with a reason in ``unread``, never ``0``.
"""

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict, cast

from teatree.core.admission.headless_status import HeadlessAdmissionJson
from teatree.core.admission.measured_admission import DATA_DISK, WORKSPACE_DISK
from teatree.core.factory.live_sessions import STALE_AFTER_SECONDS
from teatree.core.models import FactoryFigures

GIB = 1024**3
PRECISION = 1
PUBLISH_INTERVAL_SECONDS = 15
UNREAD_GROUPS = ("seats", "queue", "memory", "disk", "load", "cores")

type Inputs = Mapping[str, Mapping[str, float | str | None]]


class FactoryFiguresJson(TypedDict):
    seats_busy: int | None
    seats_total: int | None
    seats_bound: int | None
    holding: str | None
    queued: int | None
    memory_used_gib: float | None
    memory_total_gib: float | None
    memory_source: str | None
    disk_used_gib: float | None
    disk_total_gib: float | None
    disk_source: str | None
    load: float | None
    cores: int | None
    measured_at: int | None
    worker: str | None
    unread: dict[str, str]


@dataclass(frozen=True)
class _Gauge:
    value: float | None = None
    total: float | None = None
    source: str | None = None
    age: float = 0.0
    unread: str = ""

    @property
    def room_left(self) -> float:
        return (self.total or 0.0) - (self.value or 0.0)


def _read(inputs: Inputs, name: str) -> tuple[float, float] | str:
    row = inputs.get(name)
    if row is None:
        return f"{name} is not in the admission inputs"
    if row.get("source") == "unavailable":
        return f"{name} is unavailable"
    value, age = row.get("value"), row.get("age")
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return f"{name} has no finite value"
    return float(value), float(age) if isinstance(age, (int, float)) and math.isfinite(age) else 0.0


def _used_of(inputs: Inputs, *, source: str, total: str, available: str, unit: float) -> _Gauge:
    whole, free = _read(inputs, total), _read(inputs, available)
    if isinstance(whole, str):
        return _Gauge(unread=whole)
    if isinstance(free, str):
        return _Gauge(unread=free)
    return _Gauge(
        value=max(0.0, whole[0] - free[0]) / unit,
        total=whole[0] / unit,
        source=source,
        age=max(whole[1], free[1]),
    )


def _less_room_left(inputs: Inputs, volumes: tuple[tuple[str, str], ...]) -> _Gauge:
    gauges = [
        _used_of(inputs, source=source, total=f"{prefix}total", available=f"{prefix}available", unit=GIB)
        for source, prefix in volumes
    ]
    readable = [gauge for gauge in gauges if not gauge.unread]
    return min(readable, key=lambda gauge: gauge.room_left) if readable else gauges[0]


def _memory(inputs: Inputs) -> _Gauge:
    cgroup = _used_of(inputs, source="cgroup", total="cgroup.memory.total", available="cgroup.memory.available", unit=1)
    if not cgroup.unread:
        return cgroup
    return _used_of(inputs, source="host", total="memory.total", available="memory.available", unit=1)


def _single(inputs: Inputs, name: str) -> _Gauge:
    reading = _read(inputs, name)
    return _Gauge(unread=reading) if isinstance(reading, str) else _Gauge(value=reading[0], age=reading[1])


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, PRECISION)


def build_factory_figures(status: HeadlessAdmissionJson, queued: int, *, now: float, worker: str) -> FactoryFiguresJson:
    inputs = status["inputs"]
    memory = _memory(inputs)
    disk = _less_room_left(inputs, (("workspace", WORKSPACE_DISK), ("data", DATA_DISK)))
    load = _single(inputs, "load")
    cores = _single(inputs, "cores")
    gauges = {"memory": memory, "disk": disk, "load": load, "cores": cores}
    ages = [gauge.age for gauge in gauges.values() if not gauge.unread]
    return FactoryFiguresJson(
        seats_busy=status["occupied"],
        seats_total=status["ceiling"],
        seats_bound=status["bound"],
        holding=status["holding"],
        queued=queued,
        memory_used_gib=_rounded(memory.value),
        memory_total_gib=_rounded(memory.total),
        memory_source=memory.source,
        disk_used_gib=_rounded(disk.value),
        disk_total_gib=_rounded(disk.total),
        disk_source=disk.source,
        load=_rounded(load.value),
        cores=None if cores.value is None else round(cores.value),
        measured_at=round(now - max(ages, default=0.0)),
        worker=worker,
        unread={group: gauge.unread for group, gauge in gauges.items() if gauge.unread},
    )


def withheld_figures(reason: str, *, measured_at: int | None = None, worker: str | None = None) -> FactoryFiguresJson:
    return FactoryFiguresJson(
        seats_busy=None,
        seats_total=None,
        seats_bound=None,
        holding=None,
        queued=None,
        memory_used_gib=None,
        memory_total_gib=None,
        memory_source=None,
        disk_used_gib=None,
        disk_total_gib=None,
        disk_source=None,
        load=None,
        cores=None,
        measured_at=measured_at,
        worker=worker,
        unread=dict.fromkeys(UNREAD_GROUPS, reason),
    )


def read_factory_figures(now: float | None = None) -> FactoryFiguresJson:
    """The newest published figures, or every figure null with its reason when none exists or it is stale."""
    row = FactoryFigures.objects.newest()
    if row is None:
        return withheld_figures("no worker has published figures")
    figures = cast("FactoryFiguresJson", row.figures)
    measured_at = figures["measured_at"]
    if measured_at is None or (time.time() if now is None else now) - measured_at > STALE_AFTER_SECONDS:
        reason = f"the worker's newest reading is older than {STALE_AFTER_SECONDS}s"
        return withheld_figures(reason, measured_at=measured_at, worker=figures["worker"])
    return figures
