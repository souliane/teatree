import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from itertools import pairwise

PERCENT = 100
MIN_SAMPLES = 20
WINDOW_SECONDS = 1200
METRIC_MAX_AGE_SECONDS = 120
OPTIONAL_EVIDENCE = frozenset({"latency", "completion"})
#: The only fixed seat ceiling, an emergency stop far above ordinary load: measured lines decide below.
EMERGENCY_SEAT_CAP = 64
#: The most seats one settle interval adds while no line holds: agents started together outrun the memory samples.
ADMISSION_STEP = 4
# Room for one ticket workspace before any growth is measured: a checkout with its venv measured 0.80 GiB, 33,367 files.
MINIMUM_FREE_BYTES = 1024**3
MINIMUM_FREE_INODES = 40_000
WORKSPACE_DISK = "disk."
DATA_DISK = "disk.data."
REQUIRED = frozenset(
    {
        "cpu.busy",
        "cpu.some",
        "cpu.full",
        "io.some",
        "io.full",
        "memory.some",
        "memory.full",
        "memory.available",
        "memory.total",
        "cores",
        "load",
        "swap.in",
        "swap.out",
        "disk.available",
        "disk.total",
        "disk.block",
        "tasks.running",
    }
)


@dataclass(frozen=True)
class Metric:
    value: float
    source: str
    at: float
    scope: str

    def valid(self, now: float) -> bool:
        return bool(
            isinstance(self.source, str)
            and bool(self.source.strip())
            and isinstance(self.scope, str)
            and bool(self.scope.strip())
            and isinstance(self.value, (int, float))
            and not isinstance(self.value, bool)
            and isinstance(self.at, (int, float))
            and math.isfinite(self.at)
            and math.isfinite(self.value)
            and self.value >= 0
            and 0 <= now - self.at <= METRIC_MAX_AGE_SECONDS
        )

    def status(self, now: float) -> dict[str, float | str | None]:
        return {
            "value": self.value if isinstance(self.value, (int, float)) and math.isfinite(self.value) else None,
            "source": self.source if isinstance(self.source, str) else "",
            "age": now - self.at if isinstance(self.at, (int, float)) and math.isfinite(self.at) else None,
            "scope": self.scope if isinstance(self.scope, str) else "",
            "danger": None,
        }


@dataclass(frozen=True)
class Sample:
    at: float
    metrics: dict[str, Metric]

    def valid(self, now: float) -> bool:
        return (
            self.metrics.keys() >= REQUIRED
            and all(metric.valid(now) for name, metric in self.metrics.items() if name not in OPTIONAL_EVIDENCE)
            and self.metrics["cores"].value >= 1
            and self.metrics["memory.total"].value > 0
            and self.metrics["cpu.busy"].value <= 1
            and self.metrics["memory.available"].value <= self.metrics["memory.total"].value
        )


@dataclass(frozen=True)
class Decision:
    count: int
    reason: str
    bound: int
    hold: bool
    inputs: dict[str, dict[str, float | str | None]]


def percentile(values: list[float]) -> float:
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def _trend_rising(current: Sample, name: str) -> bool:
    """The kernel's own trend: the 10 s average above the 60 s average above the 300 s average."""
    short, middle, long = (current.metrics.get(key) for key in (name, f"{name}.avg60", f"{name}.avg300"))
    if short is None or middle is None or long is None:
        return False
    return short.value > middle.value > long.value


def _step(name: str, history: list[Sample], current: Sample) -> float:
    """The largest fall of *name* between two consecutive samples of the window: one measured start-up step."""
    rows = [row for row in [*history, current] if name in row.metrics]
    return max(
        (max(0.0, before.metrics[name].value - after.metrics[name].value) for before, after in pairwise(rows)),
        default=0.0,
    )


def _memory_share(name: str, current: Sample) -> float:
    """One added seat's memory: the machine's memory per core (cores >= 4)."""
    total = current.metrics[name.removesuffix("available") + "total"].value
    cores = current.metrics.get("cgroup.cpu.limit") if name.startswith("cgroup.") else None
    # Memory per core, never more than a quarter of the limit: on a one- or two-core host or cgroup a larger
    # floor would read ordinary memory use as peril, or need all memory free to admit one seat.
    return total / max(4.0, cores.value if cores is not None else current.metrics["cores"].value)


def _memory_footprint(name: str, current: Sample, history: list[Sample]) -> float:
    """The memory kept free: the largest measured step, never less than one seat's share."""
    return max(_memory_share(name, current), _step(name, history, current))


def _disk_seat(prefix: str, current: Sample, history: list[Sample]) -> tuple[float, float]:
    """(floor, one seat's growth) for free bytes or inodes on the workspace or data volume."""
    name = prefix + "available"
    rows = [row for row in [*history, current] if name in row.metrics]
    growth = [
        max(0, before.metrics[name].value - after.metrics[name].value)
        / max(1, before.metrics["tasks.running"].value, after.metrics["tasks.running"].value)
        for before, after in pairwise(rows)
    ]
    # f_bavail and f_favail already leave out the filesystem's reserve for root (ext4: 5%), so it is not added again.
    inodes = prefix.endswith("inodes.")
    allocation = 1 if inodes else current.metrics[prefix + "block"].value
    minimum = MINIMUM_FREE_INODES if inodes else MINIMUM_FREE_BYTES
    return max(allocation, minimum), percentile(growth) if growth else 0.0


PERIL = "peril"
FULL = "full"
#: Free memory short of a full reserve per added seat, yet room for the added seats beside one reserve.
ROOM = "room"
# Stall percentages under which a rising trend is noise, not saturation (an idle 16-core box measured cpu some 13).
RISING_FLOOR_PERCENT = {"some": 20.0, "full": 2.0}


def _capacity_verdict(name: str, current: Sample, history: list[Sample], seats: int) -> tuple[float, str | None]:
    """Available RAM or free disk: below one seat is peril, below the seats to add only stops growth."""
    value = current.metrics[name].value
    if name.startswith("disk."):
        floor, seat = _disk_seat(name.removesuffix("available"), current, history)
        line = floor + seat * max(1, seats)
        return line, PERIL if value <= floor + seat else FULL if value <= line else None
    reserve = _memory_footprint(name, current, history)
    line = reserve + _memory_share(name, current) * seats
    if value < reserve:
        return line, PERIL
    if value < line:
        return line, FULL
    return line, ROOM if value < reserve * (1 + seats) else None


def _pressure_verdict(name: str, current: Sample, *, paging: bool) -> tuple[float, str | None]:
    """PSI at its limit, or a memory stall over its floor rising while pages move, is peril; a rise over it holds."""
    value = current.metrics[name].value
    rising = _trend_rising(current, name)
    floor = RISING_FLOOR_PERCENT["full" if name.endswith(".full") else "some"]
    if value >= PERCENT or (name.endswith("memory.full") and rising and paging and value >= floor):
        return float(PERCENT), PERIL
    return float(PERCENT), FULL if rising and value >= floor else None


def _count_verdict(name: str, current: Sample, history: list[Sample]) -> tuple[float, str | None]:
    """A kill count above its lowest reading of the window: memory ran out there, so no seat is added."""
    metric = current.metrics[name]
    earlier = [
        row.metrics[name].value for row in history if name in row.metrics and row.metrics[name].source == metric.source
    ]
    line = min(earlier, default=metric.value)
    return line, FULL if metric.value > line else None


CAPACITY = frozenset(
    {
        "memory.available",
        "cgroup.memory.available",
        *(volume + reading for volume in (WORKSPACE_DISK, DATA_DISK) for reading in ("available", "inodes.available")),
    }
)


OUT_OF_MEMORY_COUNTS = (".memory.oom", ".memory.oom_kill")
_MEMORY_LINES = ("memory.available", "cgroup.memory.available")

type MeasuredInputs = Mapping[str, Mapping[str, float | str | None]]


def capacity_danger(inputs: MeasuredInputs) -> str | None:
    """The first capacity line at or under its danger line; memory nobody measured counts as one."""
    if not any(name in inputs for name in _MEMORY_LINES):
        return "memory unmeasured"
    for name in sorted(CAPACITY & inputs.keys()):
        value, danger = inputs[name].get("value"), inputs[name].get("danger")
        if not isinstance(value, int | float) or not isinstance(danger, int | float):
            return f"{name} unmeasured"
        if value <= danger:
            return f"{name}={value:g} at or under its danger line {danger:g}"
    return None


@dataclass(frozen=True)
class _Assessment:
    lines: dict[str, float]
    peril: list[str]
    full: list[str]
    room: list[str]

    def holding(self, *, room_holds: bool) -> list[str]:
        return [name for name in self.lines if name in self.full or (room_holds and name in self.room)]


def _assess(current: Sample, history: list[Sample], seats: int) -> _Assessment:
    """Danger lines, the lines in PERIL (shed one seat), those that stop growth (hold) and memory with ROOM."""
    metrics = current.metrics
    paging = any(metrics[name].value > 0 for name in ("swap.in", "swap.out") if name in metrics)
    lines: dict[str, float] = {}
    verdicts: dict[str, str | None] = {}
    for name in metrics:
        if name in CAPACITY:
            lines[name], verdicts[name] = _capacity_verdict(name, current, history, seats)
        elif name == "cpu.busy":
            # One core free, and never below half the machine: a one-core host is not saturated at zero busy.
            lines[name] = max(0.5, 1 - 1 / metrics["cores"].value)
            verdicts[name] = FULL if metrics[name].value >= lines[name] else None
        elif name.endswith(OUT_OF_MEMORY_COUNTS):
            lines[name], verdicts[name] = _count_verdict(name, current, history)
        elif name.endswith((".some", ".full")):
            lines[name], verdicts[name] = _pressure_verdict(name, current, paging=paging)
    named = {kind: [name for name, verdict in verdicts.items() if verdict == kind] for kind in (PERIL, FULL, ROOM)}
    return _Assessment(lines, named[PERIL], named[FULL], named[ROOM])


@dataclass(frozen=True)
class AdmissionContext:
    now: float
    running: int
    slots: int | None
    previous: int
    changed_at: float
    settle_seconds: float
    #: The seats a predecessor generation held when it handed over to this one. Growth may return to that level at
    #: once instead of one seat per interval from the tasks running now; the peril and saturation lines still decide.
    inherited: int = 0

    @property
    def settled(self) -> bool:
        return self.now - self.changed_at >= self.settle_seconds


def _history(samples: list[Sample], current: Sample, now: float) -> list[Sample]:
    """Earlier valid samples of the window measured from the same sources and scopes as *current*."""
    return [
        row
        for row in samples[:-1]
        if 0 < now - row.at <= WINDOW_SECONDS
        and row.valid(row.at)
        and all(
            name in row.metrics
            and row.metrics[name].scope == metric.scope
            and row.metrics[name].source == metric.source
            for name, metric in current.metrics.items()
            if name in REQUIRED
        )
    ]


def decide(samples: list[Sample], context: AdmissionContext) -> Decision:
    if context.inherited > context.running:
        lifted = _decide(samples, context)
        # Seats a line cannot take all at once never stall the ordinary ramp from the running tasks.
        return lifted if not lifted.hold else _decide(samples, replace(context, inherited=0))
    return _decide(samples, context)


def seat_bound(slots: int | None) -> int:
    """The emergency cap (no slots: none; unknown slots: one nominal seat)."""
    if slots is None:
        return 1
    return 0 if slots <= 0 else EMERGENCY_SEAT_CAP


def reader_bound(slots: int | None) -> int:
    """The cap on a count another process decided: a process with no slots of its own takes the decider's bound."""
    return seat_bound(EMERGENCY_SEAT_CAP if slots is None else slots)


def seat_ceiling(slots: int | None) -> int:
    """The seat bound, never past the installed slots."""
    bound = seat_bound(slots)
    return bound if slots is None else min(bound, slots)


def _widest_fit(
    current: Sample, history: list[Sample], context: AdmissionContext, held: int, floor: int
) -> tuple[int, _Assessment] | None:
    """The largest count above *floor* within the step that no line holds, with the lines it was judged on."""
    running, standing = context.running, max(context.running, context.inherited)
    widest = min(
        seat_ceiling(context.slots),
        max(context.previous, standing) + ADMISSION_STEP * context.settled,
        # The step's free seats plus the seat held for expedited work.
        standing + ADMISSION_STEP + 1,
    )
    for count in range(widest, floor, -1):
        assessment = _assess(current, history, count - running)
        if not assessment.peril and not assessment.holding(room_holds=bool(assessment.full) or held >= count):
            return count, assessment
    return None


def _decide(samples: list[Sample], context: AdmissionContext) -> Decision:
    now, running, slots, previous = context.now, context.running, context.slots, context.previous
    bound = seat_bound(slots)
    current = samples[-1] if samples else None
    inputs = {} if current is None else {name: metric.status(now) for name, metric in current.metrics.items()}
    for name in REQUIRED - inputs.keys():
        inputs[name] = {"value": None, "source": "unavailable", "age": None, "scope": "", "danger": None}
    if slots is None or current is None or not current.valid(now):
        return Decision(
            min(1, bound),
            "slots-unavailable" if slots is None else "metrics-unavailable",
            bound,
            hold=True,
            inputs=inputs,
        )
    history = _history(samples, current, now)
    settled = context.settled
    # The one-seat ramp, which peril and holding judge: one free seat plus the expedited one. A successor
    # counts the seats its predecessor handed over as running: the drain parked them, they were not shed.
    target = min(bound, max(previous, running, context.inherited) + settled, max(running, context.inherited) + 2)
    assessment = _assess(current, history, max(1, target - running))
    for name, line in assessment.lines.items():
        inputs[name]["danger"] = line
    if assessment.peril:
        # Shed one seat per settle interval; never authorise a new process while a peril line is crossed.
        count = max(0, min(previous - settled, running))
        return Decision(min(bound, count), "peril: " + ", ".join(assessment.peril), bound, hold=True, inputs=inputs)
    # Saturation never raises the count. A seat a finishing task frees stays inside it, and the seat booking
    # gives that seat to expedited work first (ordinary work stops one seat short of the count).
    # With nothing of ours running the box is busy with other work: the one nominal seat stays a
    # recoverable delivery path instead of a count stuck at zero.
    held = min(bound, max(previous, 1) if running == 0 else previous)
    # Memory room lifts a hold only when it raises the count; otherwise it holds as a reserve per seat would.
    if holding := assessment.holding(room_holds=bool(assessment.full) or held >= target):
        # A hold keeps no more than the one-seat ramp would have, so seats the step granted never start into it.
        kept = min(held, max(running, context.inherited) + 2)
        return Decision(kept, "holding: " + ", ".join(holding), bound, hold=True, inputs=inputs)
    # A cold start has no measured fall to size a larger step by, so it keeps the one-seat ramp.
    if history and (fit := _widest_fit(current, history, context, held, target)) is not None:
        target, assessment = fit
        for name, line in assessment.lines.items():
            inputs[name]["danger"] = line
    reason = "cold-start" if not history else ("headroom" if settled else "settling")
    return Decision(target, reason, bound, hold=False, inputs=inputs)
