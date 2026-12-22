from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.admission import measured_admission
from teatree.core.admission.measured_admission import (
    ADMISSION_STEP,
    EMERGENCY_SEAT_CAP,
    MINIMUM_FREE_BYTES,
    MINIMUM_FREE_INODES,
    AdmissionContext,
    Decision,
    Metric,
    Sample,
    percentile,
)
from teatree.core.admission.measured_admission import decide as measured_decide

GIB = 1024**3


def decide(samples: list[Sample], **kwargs: object) -> Decision:
    return measured_decide(samples, AdmissionContext(**kwargs))


def sample(at: float = 1200, *, busy: float = 0.30, psi: float = 10, available: float = 48.2) -> Sample:
    values = {
        "cpu.busy": busy,
        "cpu.some": psi,
        "cpu.full": 0.0,
        "io.some": 0.0,
        "io.full": 0.0,
        "memory.some": 0.0,
        "memory.full": 0.0,
        "memory.available": available,
        "memory.total": 62.8,
        "cores": 16.0,
        "load": 42.7,
        "swap.in": 0.0,
        "swap.out": 0.0,
        "disk.available": 100.0 * GIB,
        "disk.total": 300.0 * GIB,
        "disk.block": 1.0,
        "disk.inodes.available": 10.0**7,
        "disk.inodes.total": 2.0 * 10**7,
        "tasks.running": 4.0,
    }
    return Sample(at, {key: Metric(value, "/proc/" + key, at, "host") for key, value in values.items()})


def history(*, busy: float = 0.40, psi: float = 20) -> list[Sample]:
    return [sample(at, busy=busy, psi=psi) for at in range(0, 1200, 60)]


def decision(current: Sample | None = None, **kwargs: object) -> Decision:
    args = {"now": 1200, "running": 4, "slots": 20, "previous": 4, "changed_at": 1140, "settle_seconds": 60}
    args.update(kwargs)
    return decide([*history(), current or sample()], **args)


def test_headroom_ramps_up_to_the_step_per_settle_interval() -> None:
    assert decision().count == 4 + ADMISSION_STEP
    assert decision(changed_at=1170).count == 4
    # Never more than the step's free seats and the expedited one above the running tasks.
    assert decision(running=2).count == 2 + ADMISSION_STEP + 1


def test_vm_box_busy_cpu_holds_growth_and_keeps_the_expedited_seat() -> None:
    result = decision(sample(busy=0.997, psi=72), running=8, previous=8)
    # Saturated CPU is not peril: growth stops and the count never rises while it lasts.
    assert result.count == 8
    assert result.hold
    assert result.reason == "holding: cpu.busy"
    assert result.inputs["load"]["value"] == pytest.approx(42.7)
    assert result.inputs["cores"]["value"] == 16
    assert result.inputs["cpu.busy"]["value"] == pytest.approx(0.997)
    assert result.inputs["memory.available"]["value"] == pytest.approx(48.2)


def test_load_is_reported_without_braking_headroom() -> None:
    current = sample()
    current.metrics["load"] = Metric(99, "/proc/load", 1200, "host")
    result = decision(current)
    assert result.count == 8
    assert not result.hold


def test_cpu_and_pressure_lines_are_the_machines_physical_limits_not_recent_history() -> None:
    low = decision()
    high = decide(
        [*history(busy=0.6, psi=30), sample()],
        now=1200,
        running=4,
        slots=20,
        previous=4,
        changed_at=1140,
        settle_seconds=60,
    )
    for result in (low, high):
        assert result.inputs["cpu.busy"]["danger"] == pytest.approx(1 - 1 / 16)
        assert result.inputs["cpu.some"]["danger"] == 100
        assert result.count == 8


def test_saturated_history_cannot_raise_the_physical_limit() -> None:
    result = decide(
        [*history(busy=0.997, psi=72), sample(busy=0.997, psi=72)],
        now=1200,
        running=8,
        slots=20,
        previous=8,
        changed_at=1140,
        settle_seconds=60,
    )
    assert result.inputs["cpu.busy"]["danger"] == pytest.approx(0.9375)
    assert result.hold


@pytest.mark.parametrize(
    ("slots", "expected"),
    [(20, 8), (6, 6), (5, 5), (0, 0)],
)
def test_the_slot_count_bounds_the_step(slots: int, expected: int) -> None:
    # Four running, one settled interval: the step gives eight, never past the slots; the one-seat ramp gives five.
    assert decision(slots=slots).count == expected


def test_a_thirteenth_seat_is_admitted_with_twelve_occupied_when_measured_headroom_allows() -> None:
    result = decision(running=12, previous=12, slots=12)
    assert result.count == 13
    assert result.reason == "headroom"
    assert result.bound == EMERGENCY_SEAT_CAP


def test_worked_example_of_cpu_saturation_holds_at_twelve() -> None:
    # cpu.busy 0.988 against 0.9375 (16 cores), MemAvailable 19.1 GiB, 12 occupied.
    context = {"now": 1200, "running": 12, "previous": 12, "slots": 12, "changed_at": 1140, "settle_seconds": 60}
    saturated = [sample(at, busy=0.988, psi=35.9, available=19.1) for at in range(0, 1260, 60)]
    result = decide(saturated, **context)
    assert result.count == 12
    assert result.reason == "holding: cpu.busy"
    # Once CPU falls to 0.80 with 49.9 GiB free, growth resumes past the old twelve, one seat per interval.
    freed = decide([sample(at, busy=0.80, psi=10, available=49.9) for at in range(0, 1260, 60)], **context)
    assert freed.count == 13


def test_memory_peril_still_refuses_any_new_seat_past_the_slot_count() -> None:
    result = decision(sample(available=3.0), running=14, previous=14, slots=12)
    assert result.reason == "peril: memory.available"
    assert result.count <= 14
    assert result.hold


def test_the_emergency_cap_is_the_only_fixed_ceiling() -> None:
    capped = decision(running=EMERGENCY_SEAT_CAP, previous=EMERGENCY_SEAT_CAP, slots=12)
    assert capped.count == EMERGENCY_SEAT_CAP


def test_cold_start_grows_one_seat_per_interval_from_the_running_tasks() -> None:
    fresh = decide([sample()], now=1200, running=0, slots=20, previous=1, changed_at=0, settle_seconds=60)
    assert fresh.count == 2
    assert fresh.reason == "cold-start"
    assert not fresh.hold
    # After a deploy the state starts at one seat while ten tasks still run: no twenty-minute pin at one.
    after_deploy = decide([sample()], now=1200, running=10, slots=12, previous=1, changed_at=0, settle_seconds=60)
    assert after_deploy.count == 11
    assert after_deploy.reason == "cold-start"


@pytest.mark.parametrize("kind", ["missing", "stale", "malformed", "unattributed", "future"])
def test_unavailable_metrics_never_expand(kind: str) -> None:
    current = sample()
    metrics = dict(current.metrics)
    if kind == "missing":
        metrics.pop("io.full")
    else:
        metric = metrics["cpu.busy"]
        metrics["cpu.busy"] = replace(
            metric,
            **{
                "stale": {"at": 900},
                "malformed": {"value": float("nan")},
                "unattributed": {"scope": ""},
                "future": {"at": 1201},
            }[kind],
        )
    result = decision(replace(current, metrics=metrics))
    assert result.count == 1
    assert result.reason == "metrics-unavailable"
    assert result.hold


def kernel_trend(current: Sample, name: str, avg60: float, avg300: float) -> Sample:
    current.metrics[name + ".avg60"] = Metric(avg60, "/proc/pressure", current.at, "host")
    current.metrics[name + ".avg300"] = Metric(avg300, "/proc/pressure", current.at, "host")
    return current


def test_pressure_rising_by_the_kernels_own_trend_stops_growth() -> None:
    # A measured reading: cpu some avg10=26.64 avg60=14.47 avg300=11.82 (rising).
    rising = decision(kernel_trend(sample(psi=26.64), "cpu.some", 14.47, 11.82))
    assert rising.reason == "holding: cpu.some"
    assert rising.count == 4  # never raised while pressure rises
    assert rising.hold
    # avg10=23.74 avg60=24.66 avg300=15.20 is falling back: growth resumes.
    falling = decision(kernel_trend(sample(psi=23.74), "cpu.some", 24.66, 15.20))
    assert falling.reason == "headroom"
    assert falling.count == 8
    assert not falling.hold


@pytest.mark.parametrize(
    ("name", "short", "avg60", "avg300"),
    [("cpu.some", 13.0, 8.0, 5.0), ("io.some", 4.0, 2.0, 1.0), ("io.full", 0.5, 0.2, 0.1)],
    ids=["cpu some at 13", "io some at 4", "io full at 0.5"],
)
def test_a_rising_but_low_pressure_line_does_not_stop_growth(
    name: str, short: float, avg60: float, avg300: float
) -> None:
    # cpu some 13.0 and rising holds the count below its seats.
    current = kernel_trend(sample(), name, avg60, avg300)
    current.metrics[name] = Metric(short, "/proc/" + name, 1200, "host")
    result = decision(current)
    assert result.reason == "headroom"
    assert result.count == 8
    assert not result.hold


@pytest.mark.parametrize(
    ("name", "short", "avg60", "avg300"),
    [
        ("cpu.some", 20.0, 15.0, 10.0),
        ("io.full", 2.0, 1.0, 0.5),
        # A measured reading, load 29.84 on 16 cores: cpu some 54.78 > 53.47 > 43.97, memory full 2.07 > 0.59 > 0.18.
        ("cpu.some", 54.78, 53.47, 43.97),
        ("memory.full", 2.07, 0.59, 0.18),
    ],
    ids=[
        "cpu some at its floor",
        "io full at its floor",
        "cpu some on the loaded box",
        "memory full on the loaded box",
    ],
)
def test_a_rising_pressure_line_at_its_floor_still_stops_growth(
    name: str, short: float, avg60: float, avg300: float
) -> None:
    current = kernel_trend(sample(), name, avg60, avg300)
    current.metrics[name] = Metric(short, "/proc/" + name, 1200, "host")
    result = decision(current)
    assert result.reason == f"holding: {name}"
    assert result.count == 4
    assert result.hold


def test_completion_and_latency_are_reported_and_never_hold() -> None:
    for name, earlier, latest in [("latency", 30, 90), ("completion", 0.8, 0.2)]:
        samples = history()
        for previous in samples:
            previous.metrics[name] = Metric(earlier, "task-attempts", previous.at, "host")
        current = sample()
        current.metrics[name] = Metric(latest, "task-attempts", 1200, "host")
        result = decide(
            [*samples, current], now=1200, running=4, slots=20, previous=4, changed_at=1140, settle_seconds=60
        )
        assert result.count == 8
        assert not result.hold
        assert result.inputs[name]["value"] == latest
        assert result.inputs[name]["danger"] is None


def test_status_reports_source_age_danger_and_change() -> None:
    result = decision()
    assert result.inputs["cpu.some"] == {
        "value": 10,
        "source": "/proc/cpu.some",
        "age": 0,
        "scope": "host",
        "danger": 100,
    }
    assert result.bound == EMERGENCY_SEAT_CAP
    assert result.reason == "headroom"
    assert result.count == 8


def test_removed_admission_symbols_are_absent() -> None:
    root = Path(__file__).resolve().parents[2]
    files = [
        root / "src/teatree/seam_default/runtime_facet.py",
        root / "src/teatree/core/agent_admission.py",
        root / "src/teatree/core/admission/lanes.py",
    ]
    for path in files:
        text = path.read_text()
        for removed in (
            "capped_lane_widths",
            "CappedAdmissionCeiling",
            "CappedLaneWidths",
            "cap_lane_widths",
            "LaneWidths",
            "ANSWERING_LANE_WIDTH",
            "_shed_denial",
            "PressureBand",
        ):
            assert removed not in text, (path, removed)


def test_io_at_its_physical_limit_holds_even_during_cold_start() -> None:
    current = sample()
    current.metrics["io.full"] = Metric(100, "/proc/io.full", 1200, "host")
    result = decide([current], now=1200, running=1, slots=20, previous=1, changed_at=0, settle_seconds=60)
    assert result.hold
    assert result.count == 0


def test_memory_only_pressure_reduces_the_count() -> None:
    result = decision(sample(available=2))
    assert result.hold
    assert result.count < 4
    assert "memory.available" in result.reason


def test_percentile_is_nearest_rank_p95() -> None:
    assert percentile([float(value) for value in range(1, 21)]) == 19
    assert percentile([5.0]) == 5


@pytest.mark.parametrize("value", ["unreadable", None, True])
def test_wrongly_typed_metrics_are_unavailable(value: object) -> None:
    current = sample()
    current.metrics["cpu.busy"] = Metric(value, "/proc/stat", 1200, "host")
    result = decision(current)
    assert result.reason == "metrics-unavailable"
    assert result.count == 1


def test_peril_with_a_free_seat_drops_to_the_running_tasks_one_seat_at_a_time() -> None:
    # Nine seats, eight running (one seat free): peril takes away exactly that free seat, not two.
    assert decision(sample(available=2), running=8, previous=9).count == 8
    assert decision(sample(available=2), running=8, previous=9, changed_at=1170).count == 8


def test_peril_sheds_one_seat_per_settle_interval_and_admits_nothing_new() -> None:
    settled = decision(sample(available=2), running=8, previous=8)
    assert settled.count == 7
    assert settled.reason == "peril: memory.available"
    unsettled = decision(sample(available=2), running=8, previous=8, changed_at=1170)
    assert unsettled.count == 8  # equal to the running tasks: nothing new starts
    idle = decision(sample(available=2), running=0, previous=1)
    assert idle.count == 0  # the nominal seat never authorises a process into peril


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_reported_values_are_unavailable(value: float) -> None:
    current = sample()
    current.metrics["load"] = Metric(value, "/proc/loadavg", 1200, "host")
    result = decision(current)
    assert result.reason == "metrics-unavailable"
    assert result.count == 1


def test_status_input_age_is_measured() -> None:
    result = decision(sample(1195))
    assert result.inputs["cpu.some"]["age"] == 5


def test_memory_danger_uses_each_samples_own_limit() -> None:
    samples = history()
    for row in samples:
        row.metrics["cgroup.memory.total"] = Metric(8, "/sys/fs/cgroup/memory.max", row.at, "cgroup")
        row.metrics["cgroup.memory.available"] = Metric(6, "/sys/fs/cgroup/memory.current", row.at, "cgroup")
    current = sample()
    current.metrics["cgroup.memory.total"] = Metric(16, "/sys/fs/cgroup/memory.max", 1200, "cgroup")
    current.metrics["cgroup.memory.available"] = Metric(12, "/sys/fs/cgroup/memory.current", 1200, "cgroup")
    current.metrics["cgroup.cpu.limit"] = Metric(15, "/sys/fs/cgroup/cpu.max", 1200, "cgroup")
    result = decide([*samples, current], now=1200, running=4, slots=20, previous=4, changed_at=1140, settle_seconds=60)
    # One seat = the limit's memory per core (16 GiB / 15 cores); the line keeps one reserve and one per added seat.
    assert result.inputs["cgroup.memory.available"]["danger"] == pytest.approx(16 / 15 * (1 + ADMISSION_STEP))
    assert not result.hold


MINIMUM = {"disk.available": MINIMUM_FREE_BYTES, "disk.inodes.available": MINIMUM_FREE_INODES}


@pytest.mark.parametrize("metric", ["disk.available", "disk.inodes.available"])
def test_workspace_growth_sets_disk_danger_line(metric: str) -> None:
    samples = history()
    current = sample()
    # Ten units per task per observation; twenty growth observations.
    for index, row in enumerate([*samples, current]):
        row.metrics[metric] = Metric(MINIMUM[metric] + 1000 - index * 40, "/workspace/statvfs", row.at, "volume:1")
        row.metrics["tasks.running"] = Metric(4, "Task.live", row.at, "host")
    current.metrics[metric] = Metric(MINIMUM[metric] + 10, "/workspace/statvfs", 1200, "volume:1")
    result = decide([*samples, current], now=1200, running=4, slots=20, previous=4, changed_at=1140, settle_seconds=60)
    assert result.hold
    assert metric in result.reason
    assert result.inputs[metric]["danger"] == MINIMUM[metric] + 10  # the minimum free + p95 10 for one seat


def volume_sample(at: float = 1200, **free: float) -> Sample:
    """The sample() host on a roomy 4096-byte-block volume, with the free space or inodes named in *free*."""
    current = sample(at)
    roomy = {"disk.available": 9 * GIB, "disk.inodes.available": 900_000, "disk.block": 4096}
    for name, value in {**roomy, **free}.items():
        current.metrics[name] = Metric(value, "os.statvfs(/workspace)", at, "volume:1")
    return current


def decide_one(current: Sample) -> Decision:
    return decide([current], now=1200, running=4, slots=20, previous=4, changed_at=1140, settle_seconds=60)


@pytest.mark.parametrize(
    ("name", "floor"), [("disk.available", MINIMUM_FREE_BYTES), ("disk.inodes.available", MINIMUM_FREE_INODES)]
)
def test_the_disk_floor_counts_the_reserve_once(name: str, floor: float) -> None:
    # statvfs reports the free space of a non-root user: the volume's own reserve for root is already out of it.
    result = decide_one(volume_sample())

    assert not result.reason.startswith("peril")
    assert not result.hold
    assert result.inputs[name]["danger"] == floor


@pytest.mark.parametrize(
    ("name", "free"),
    [("disk.available", 0), ("disk.available", 4096), ("disk.inodes.available", 0), ("disk.inodes.available", 1)],
)
def test_a_volume_at_its_allocation_unit_or_below_is_peril(name: str, free: float) -> None:
    result = decide_one(volume_sample(**{name: free}))

    assert result.reason == f"peril: {name}"


@pytest.mark.parametrize("measured", ["no history", "flat history"])
@pytest.mark.parametrize(("name", "free"), [("disk.available", 2 * 4096), ("disk.inodes.available", 2)])
def test_a_nearly_full_volume_with_no_measured_growth_admits_nothing(name: str, free: float, measured: str) -> None:
    current = volume_sample(**{name: free})
    earlier = [] if measured == "no history" else [volume_sample(at, **{name: free}) for at in range(0, 1200, 60)]

    result = decide([*earlier, current], now=1200, running=4, slots=20, previous=4, changed_at=1140, settle_seconds=60)

    assert result.reason == f"peril: {name}"
    assert result.hold
    assert result.count <= 4


@pytest.mark.parametrize("kind", ["missing", "stale"])
def test_disk_is_required_and_fresh(kind: str) -> None:
    current = sample()
    if kind == "missing":
        current.metrics.pop("disk.available", None)
    else:
        current.metrics["disk.available"] = Metric(1000, "/workspace/statvfs", 900, "volume:1")
    result = decision(current)
    assert result.hold
    assert result.reason == "metrics-unavailable"
    assert "disk.available" in result.inputs
    if kind == "missing":
        assert result.inputs["disk.available"]["value"] is None
        assert result.inputs["disk.available"]["source"] == "unavailable"


def test_disk_budget_scales_with_seats_to_admit() -> None:
    samples = history()
    current = sample()
    for index, row in enumerate([*samples, current]):
        row.metrics["disk.available"] = Metric(
            MINIMUM_FREE_BYTES + 1000 - index * 40, "/workspace/statvfs", row.at, "volume:1"
        )
        row.metrics["tasks.running"] = Metric(4, "Task.live", row.at, "host")
    result = decide([*samples, current], now=1200, running=4, slots=20, previous=8, changed_at=1190, settle_seconds=60)
    # Settling keeps the eight seats: the line counts the four of them no task has taken yet.
    assert result.count == 8
    assert result.inputs["disk.available"]["danger"] == MINIMUM_FREE_BYTES + 40  # p95 10 for each of 4 seats


@pytest.mark.parametrize("name", ["swap.in", "swap.out"])
def test_paging_alone_never_holds_while_memory_is_available(name: str) -> None:
    # A measured reading: 894 pages/s swapped in with 33 GB available and no memory stall.
    current = sample(available=33)
    current.metrics[name] = replace(current.metrics[name], value=894.6)
    result = decision(current)
    assert not result.hold
    assert result.count == 8


def test_a_rising_memory_stall_while_paging_is_peril() -> None:
    # A measured reading: memory full avg10=5.58 above avg60 above avg300, swap-in active.
    current = kernel_trend(sample(), "memory.full", 2.1, 0.9)
    current.metrics["memory.full"] = Metric(5.58, "/proc/memory.full", 1200, "host")
    current.metrics["swap.in"] = Metric(120.0, "/proc/vmstat", 1200, "host")
    result = decision(current, running=9, previous=9)
    assert result.reason == "peril: memory.full"
    assert result.count == 8
    quiet = kernel_trend(sample(), "memory.full", 2.1, 0.9)
    quiet.metrics["memory.full"] = Metric(5.58, "/proc/memory.full", 1200, "host")
    held = decision(quiet, running=9, previous=9)
    assert held.reason == "holding: memory.full"
    assert held.count == 9


def test_memory_can_use_available_headroom_without_a_historic_free_fraction() -> None:
    result = decision(sample(available=40))
    assert not result.hold
    assert result.count == 8
    assert result.inputs["memory.available"]["danger"] < 40


def test_warm_idle_machine_can_grow_past_the_expedited_reservation() -> None:
    result = decision(running=0, previous=1)
    assert result.count == ADMISSION_STEP + 1
    assert not result.hold


def test_old_optional_completion_evidence_does_not_hold_fresh_host_metrics() -> None:
    current = sample()
    current.metrics["latency"] = Metric(30, "TaskAttempt", 900, "host")
    current.metrics["completion"] = Metric(1, "TaskAttempt", 900, "host")
    result = decision(current)
    assert not result.hold
    assert result.count == 8
    assert result.inputs["latency"]["age"] == 300
    assert result.inputs["latency"]["danger"] is None


def test_swap_rates_are_reported_without_a_line() -> None:
    current = sample()
    current.metrics["swap.in"] = Metric(150, "/proc/swap.in", 1200, "host")
    result = decision(current)
    assert result.inputs["swap.in"]["value"] == 150
    assert result.inputs["swap.in"]["danger"] is None
    assert not result.hold


def test_pressure_at_its_physical_limit_is_peril() -> None:
    current = sample()
    current.metrics["cpu.some"] = Metric(100, "/proc/cpu.some", 1200, "host")
    result = decision(current, running=6, previous=6)
    assert result.reason == "peril: cpu.some"
    assert result.count == 5


def test_saturation_never_raises_the_count_and_keeps_at_most_running_plus_two() -> None:
    for running, previous, kept in [(8, 8, 8), (8, 5, 5), (3, 9, 5), (0, 1, 1)]:
        result = decision(sample(busy=0.99), running=running, previous=previous)
        assert result.reason == "holding: cpu.busy"
        assert result.count == kept


@pytest.mark.parametrize(("cores", "total", "available"), [(1, 16.0, 15.0), (2, 8.0, 7.0)])
def test_small_hosts_recover_from_zero_with_fresh_healthy_evidence(cores: int, total: float, available: float) -> None:
    current = sample(busy=0.2, available=available)
    current.metrics["cores"] = Metric(cores, "/proc/stat", 1200, "host")
    current.metrics["memory.total"] = Metric(total, "/proc/meminfo", 1200, "host")
    result = decide([*history(), current], now=1200, running=0, slots=4, previous=0, changed_at=0, settle_seconds=60)
    assert result.count >= 1
    assert not result.reason.startswith("peril")


def test_a_one_core_host_at_twenty_percent_busy_is_not_saturated() -> None:
    current = sample(busy=0.2)
    current.metrics["cores"] = Metric(1, "/proc/cores", 1200, "host")
    result = decide([*history(), current], now=1200, running=1, slots=4, previous=1, changed_at=0, settle_seconds=60)
    assert result.inputs["cpu.busy"]["danger"] == pytest.approx(0.5)
    assert result.reason == "headroom"
    assert result.count == 3  # a fourth seat's memory share would need all 62.8 GiB free


def test_a_busy_box_running_none_of_our_work_keeps_the_nominal_seat() -> None:
    result = decision(sample(busy=0.99), running=0, previous=0)
    assert result.reason == "holding: cpu.busy"
    assert result.count == 1


def test_one_core_hosts_keep_a_usable_memory_floor() -> None:
    current = sample()
    current.metrics["cores"] = Metric(1, "/proc/stat", 1200, "host")
    current.metrics["cgroup.cpu.limit"] = Metric(1, "/sys/fs/cgroup/cpu.max", 1200, "cgroup")
    current.metrics["cgroup.memory.total"] = Metric(16, "/sys/fs/cgroup/memory.max", 1200, "cgroup")
    current.metrics["cgroup.memory.available"] = Metric(15, "/sys/fs/cgroup/memory.current", 1200, "cgroup")
    result = decide([current], now=1200, running=1, slots=12, previous=1, changed_at=0, settle_seconds=60)
    assert result.inputs["cgroup.memory.available"]["danger"] == 8  # a quarter of the limit per seat, two seats
    assert not result.reason.startswith("peril")


def test_saturated_cpu_with_n_minus_one_running_leaves_the_expedited_seat_free() -> None:
    result = decision(sample(busy=0.99), running=7, previous=8)
    assert result.reason == "holding: cpu.busy"
    assert result.count == 8  # 7 running, one seat left: the reserved one


def vm_box_sample(at: float, *, free: float, busy: float, some: float) -> Sample:
    """A sample from the VM box worker's literal readings (statvfs on the workspace volume)."""
    current = sample(at, busy=busy, psi=some)
    volume = {
        "disk.available": free,
        "disk.total": 316_464_824_320.0,
        "disk.block": 4096.0,
    }
    for name, value in volume.items():
        current.metrics[name] = Metric(value, "os.statvfs(/home/factory/workspace)", at, "volume:2064")
    return current


def replay(free: float, busy: float, some: float, **context: int) -> Decision:
    rows = [vm_box_sample(at, free=free, busy=busy, some=some) for at in range(0, 1260, 60)]
    return decide(rows, now=1200, slots=12, changed_at=1140, settle_seconds=60, **context)


def test_the_vm_box_reading_of_2_81_gb_free_is_the_free_space_and_the_reserve_is_not_counted_again() -> None:
    # statvfs reported 14 GB reserved for root beside the 2.81 GB: f_bavail is already what is left after it, so only
    # a measured growth per task (or an exhausted volume) stops new work; the disk reclaim acts on this reading.
    rows = [vm_box_sample(at, free=2.81e9, busy=0.6, some=10) for at in range(0, 1260, 60)]
    result = decide(rows, now=1200, slots=12, changed_at=1140, settle_seconds=60, running=8, previous=8)
    assert result.reason == "headroom"
    assert result.count == 12
    assert result.inputs["disk.available"]["danger"] == MINIMUM_FREE_BYTES


def test_replay_of_the_vm_box_disk_reclaim_holds_then_grows_past_the_slots() -> None:
    # An exhausted volume (no free block for a non-root user): shed, nothing new starts.
    full = replay(0, 0.6, 10, running=8, previous=8)
    assert full.reason == "peril: disk.available"
    assert full.count == 7
    # After the reclaim, 30.1 GB free, CPU busy 0.31: the step adds four seats in one interval.
    reclaimed = replay(30.1e9, 0.31, 26.6, running=7, previous=7)
    assert reclaimed.reason == "headroom"
    assert reclaimed.count == 11
    # At the twelve slots the step stops; past them only the one-seat ramp (running + 2) grows the count.
    assert replay(30.1e9, 0.31, 26.6, running=10, previous=11).count == 12
    assert replay(30.1e9, 0.31, 26.6, running=12, previous=12).count == 13


def test_inherited_seats_lift_the_running_cap_and_leave_the_danger_lines_in_charge() -> None:
    # A successor activates with the parked tasks not yet claimed again: the five seats handed over count as running.
    assert decision(running=0, previous=2, inherited=5).count == 5 + ADMISSION_STEP
    assert decision(running=0, previous=2).count == ADMISSION_STEP + 1
    unfit = decision(running=0, previous=2, inherited=20, slots=12)
    # 21 seats at once do not fit: the plain ramp goes on.
    assert (unfit.count, unfit.hold) == (ADMISSION_STEP + 1, False)
    assert decision(sample(available=2), running=0, previous=2, inherited=5).count == 0
    held = decision(sample(busy=0.997), running=0, previous=2, inherited=5)
    assert (held.count, held.hold) == (2, True)


def fallen(available: float) -> list[Sample]:
    """A 64 GB 16-core box whose free memory fell by 12 GB once in the window and has stayed at *available* since."""
    rows = [sample(at, available=available + 12 if at < 600 else available) for at in range(0, 1260, 60)]
    for row in rows:
        row.metrics["memory.total"] = Metric(64.0, "/proc/memory.total", row.at, "host")
    return rows


def at_free_memory(available: float, **context: int) -> Decision:
    args = {"now": 1200, "running": 2, "slots": 12, "previous": 2, "changed_at": 1140, "settle_seconds": 60}
    return decide(fallen(available), **{**args, **context})


def test_replay_of_falling_free_memory_with_room_for_a_seat_raises_the_count() -> None:
    # 26.19 GB free, a 26.85 GB line from one 13.425 GB fall counted again for the added seat.
    rows = [sample(at, available=39.615 if at < 600 else 26.19) for at in range(0, 1260, 60)]
    context = {"now": 1200, "running": 2, "slots": 12, "changed_at": 1140, "settle_seconds": 60}
    result = decide(rows, previous=2, **context)
    # Three of the step's four seats fit beside the reserve: the fourth would need 29.1 GB free.
    assert (result.reason, result.count) == ("headroom", 5)
    assert result.inputs["memory.available"]["danger"] == pytest.approx(13.425 + 3 * 62.8 / 16)
    assert decide(rows, previous=3, **context).count == 5


def test_the_memory_line_keeps_one_reserve_and_one_share_per_added_seat() -> None:
    # Reserve: the 12 GB fall; share: 64 GB over 16 cores. One seat to add, so the line is 12 + 4.
    def line(**context: int) -> float | str | None:
        return at_free_memory(16.0, **context).inputs["memory.available"]["danger"]

    assert line() == pytest.approx(16.0)
    assert line(previous=3, running=2, changed_at=1190) == pytest.approx(16.0)
    assert line(running=0, previous=2) == pytest.approx(20.0)


@pytest.mark.parametrize(
    ("available", "count", "reason"), [(15.99, 2, "holding: memory.available"), (16.0, 3, "headroom")]
)
def test_the_count_rises_only_at_or_above_one_reserve_plus_one_share(available: float, count: int, reason: str) -> None:
    result = at_free_memory(available)
    assert (result.count, result.reason) == (count, reason)


@pytest.mark.parametrize(
    ("available", "reason"), [(11.99, "peril: memory.available"), (12.0, "holding: memory.available")]
)
def test_the_peril_line_stays_the_reserve(available: float, reason: str) -> None:
    assert at_free_memory(available).reason == reason


def _legacy_capacity_verdict(name: str, current: Sample, history: list[Sample], seats: int) -> tuple[float, str | None]:
    if name.startswith("disk."):
        floor, seat = measured_admission._disk_seat(name.removesuffix("available"), current, history)
        line = floor + seat * max(1, seats)
        value = current.metrics[name].value
        return line, "peril" if value <= floor + seat else "full" if value <= line else None
    value = current.metrics[name].value
    seat = measured_admission._memory_footprint(name, current, history)
    line = seat * (1 + seats)
    return line, "peril" if value < seat else "full" if value < line else None


def test_the_memory_room_never_gives_fewer_seats_than_a_reserve_per_seat() -> None:
    checked = 0
    for available in (2.0, 11.99, 12.0, 15.99, 16.0, 20.0, 23.99, 24.0, 30.0, 48.0):
        for running in range(7):
            for previous in range(9):
                for changed_at in (1140, 1190):
                    context = {"running": running, "previous": previous, "changed_at": changed_at}
                    with patch.object(measured_admission, "_capacity_verdict", _legacy_capacity_verdict):
                        legacy = at_free_memory(available, **context)
                    assert at_free_memory(available, **context).count >= legacy.count, (available, context)
                    checked += legacy.reason == "holding: memory.available"
    assert checked


def test_a_hold_above_the_ramp_stays_a_hold_when_memory_has_room_only_for_the_ramp() -> None:
    # Six seats held while two run: the ramp alone would give four, so the memory room raises nothing.
    result = at_free_memory(20.0, running=2, previous=6)
    assert (result.count, result.hold, result.reason) == (4, True, "holding: memory.available")


@pytest.mark.parametrize(("available", "count"), [(16.0, 3), (20.0, 4), (24.0, 5), (28.0, 6), (40.0, 6)])
def test_a_step_that_does_not_fit_in_free_memory_is_not_granted(available: float, count: int) -> None:
    # Reserve 12 GB (the fall) and 4 GB per added seat: each seat of the step needs 4 GB more free, up to four.
    result = at_free_memory(available)
    assert (result.count, result.reason) == (count, "headroom")
    assert result.inputs["memory.available"]["danger"] == pytest.approx(12 + 4 * (count - 2))


def test_tasks_finishing_together_keep_the_count_and_refill_by_the_step() -> None:
    # Thirteen seats with eleven running; four end together. The one-seat ramp fell to running + 2.
    with patch.object(measured_admission, "ADMISSION_STEP", 1):
        assert decision(running=7, previous=13, slots=15).count == 9
        assert decision().count == 5
    assert decision(running=7, previous=13, slots=15).count == 12
    assert decision(running=7, previous=13, slots=15, changed_at=1190).count == 12
    assert decision(running=11, previous=12, slots=15).count == 15
    # Past the slots the count still grows one seat per interval, as it did before the step.
    assert decision(running=15, previous=15, slots=15).count == 16


@pytest.mark.parametrize(
    "current",
    [sample(busy=0.99), kernel_trend(sample(psi=26.64), "cpu.some", 14.47, 11.82)],
    ids=["saturated cpu", "rising cpu pressure"],
)
def test_a_hold_after_a_step_admits_no_more_than_the_one_seat_ramp(current: Sample) -> None:
    # The step left eight seats with four running; a hold keeps running + 2, so no ordinary task starts into it.
    result = decision(current, running=4, previous=4 + ADMISSION_STEP)
    assert result.hold
    assert result.count == 4 + 2


HELD_OR_UNMEASURED: dict[str, Callable[[], Decision]] = {
    "saturated cpu": lambda: decision(sample(busy=0.99), running=8, previous=5),
    "rising cpu pressure": lambda: decision(kernel_trend(sample(psi=26.64), "cpu.some", 14.47, 11.82)),
    "memory short of one seat": lambda: at_free_memory(15.99),
    "a hold above the ramp": lambda: at_free_memory(20.0, previous=6),
    "memory peril": lambda: decision(sample(available=2), running=8, previous=9),
    "pressure at its limit": lambda: decision(sample(psi=100), running=6, previous=6),
    "cold start": lambda: decide(
        [sample()], now=1200, running=10, slots=12, previous=1, changed_at=0, settle_seconds=60
    ),
    "stale metrics": lambda: decision(sample(1000)),
}


@pytest.mark.parametrize("case", list(HELD_OR_UNMEASURED))
def test_the_step_leaves_holds_perils_cold_starts_and_missing_metrics_as_they_were(case: str) -> None:
    with patch.object(measured_admission, "ADMISSION_STEP", 1):
        one_seat_ramp = HELD_OR_UNMEASURED[case]()
    assert HELD_OR_UNMEASURED[case]() == one_seat_ramp
