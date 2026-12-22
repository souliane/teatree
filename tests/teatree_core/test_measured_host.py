import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.core.admission.measured_admission import (
    ADMISSION_STEP,
    MINIMUM_FREE_BYTES,
    MINIMUM_FREE_INODES,
    WINDOW_SECONDS,
    AdmissionContext,
    Decision,
    Metric,
    Sample,
    decide,
)
from teatree.core.admission.measured_host import (
    CGROUP_ROOT_SETTING,
    HOST_PROC_SETTING,
    POOL_CGROUP_SETTING,
    LinuxSampler,
)
from teatree.core.factory.report import ReportKind

GIB = 1024**3
MIB = 1024**2


def proc_tree(root: Path) -> tuple[Path, Path]:
    proc, group = root / "proc", root / "group"
    (proc / "pressure").mkdir(parents=True)
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("boot-one")
    (proc / "self").mkdir()
    (proc / "self/cgroup").write_text("0::/worker\n")
    (proc / "stat").write_text("cpu  8610 0 1330 30 0 0 0 30 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16)))
    (proc / "meminfo").write_text("MemTotal: 65850572 kB\nMemAvailable: 50541363 kB\n")
    (proc / "loadavg").write_text("42.7 34 20 23/900 1\n")
    (proc / "vmstat").write_text("pswpin 0\npswpout 0\n")
    for name, some, full in [("cpu", 72, 0), ("io", 0, 0), ("memory", 0, 0)]:
        (proc / f"pressure/{name}").write_text(
            f"some avg10={some} avg60=0 avg300=0 total=0\nfull avg10={full} avg60=0 avg300=0 total=0\n"
        )
    group.mkdir()
    (group / "cpu.max").write_text("1500000 100000\n")
    (group / "memory.max").write_text("17179869184\n")
    (group / "memory.current").write_text("4294967296\n")
    (group / "cpu.pressure").write_text(
        "some avg10=61.5 avg60=0 avg300=0 total=0\nfull avg10=26.0 avg60=0 avg300=0 total=0\n"
    )
    (group / "memory.pressure").write_text(
        "some avg10=0.00 avg60=0 avg300=0 total=0\nfull avg10=0.00 avg60=0 avg300=0 total=0\n"
    )
    return proc, group


def test_linux_measurements_keep_host_and_group_scope(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    result, ticks = LinuxSampler(proc, group, workspace=tmp_path, previous_swap=(0, 0, 1140)).read(1200, (0, 0))
    result.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert ticks == (10000, 30)
    assert result.metrics["cpu.busy"].value == pytest.approx(0.997)
    assert result.metrics["cpu.some"].value == 72
    assert result.metrics["io.full"].value == 0
    assert result.metrics["memory.full"].value == 0
    assert result.metrics["cores"].value == 16
    assert result.metrics["load"].value == pytest.approx(42.7)
    assert result.metrics["cgroup.cpu.limit"].value == 15
    assert result.metrics["cgroup.cpu.some"].value == pytest.approx(61.5)
    assert result.metrics["cgroup.cpu.full"].value == 26
    assert result.metrics["cgroup.memory.available"].value == 12
    assert result.metrics["cgroup.memory.total"].value == 16
    assert result.metrics["cpu.some"].scope == "host:boot-one"
    assert result.metrics["cgroup.cpu.some"].scope == "cgroup:boot-one:/worker"
    assert result.metrics["cpu.some"].source == str(proc / "pressure/cpu")
    assert result.valid(1200)


def test_unlimited_cgroup_needs_no_group_pressure(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (group / "cpu.max").write_text("max 100000\n")
    (group / "memory.max").write_text("max\n")
    (group / "cpu.pressure").unlink()
    (group / "memory.pressure").unlink()
    result, _ = LinuxSampler(proc, group, workspace=tmp_path, previous_swap=(0, 0, 1140)).read(1200, (0, 0))
    result.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert not any(name.startswith("cgroup.") for name in result.metrics)
    assert result.valid(1200)


@pytest.mark.parametrize("file", ["pressure/cpu", "stat", "meminfo", "self/cgroup"])
def test_missing_or_malformed_source_is_unavailable(tmp_path: Path, file: str) -> None:
    proc, group = proc_tree(tmp_path)
    sampler = LinuxSampler(proc, group, workspace=tmp_path, previous_swap=(0, 0, 1140))
    control, _ = sampler.read(1200, (0, 0))
    control.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert control.valid(1200)
    (proc / file).write_text("unreadable")
    result, _ = sampler.read(1200, (0, 0))
    result.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert not result.valid(1200)


def test_limited_group_requires_its_pressure(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    sampler = LinuxSampler(proc, group, workspace=tmp_path, previous_swap=(0, 0, 1140))
    control, _ = sampler.read(1200, (0, 0))
    control.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert control.valid(1200)
    (group / "cpu.pressure").unlink()
    result, _ = sampler.read(1200, (0, 0))
    result.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert not result.valid(1200)


def test_statvfs_reads_the_actual_workspace_volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc, group = proc_tree(tmp_path)
    workspace = tmp_path / "mounted-workspaces"
    workspace.mkdir()
    seen = []

    def statvfs(path: Path) -> SimpleNamespace:
        seen.append(path)
        return SimpleNamespace(
            f_frsize=4096, f_blocks=10000, f_bfree=1000, f_bavail=100, f_files=800, f_ffree=80, f_favail=60
        )

    monkeypatch.setattr(os, "statvfs", statvfs)
    sampler = LinuxSampler(proc, group, workspace=workspace)
    result, _ = sampler.read(1200, (0, 0))
    assert seen == [workspace.resolve()]
    assert result.metrics["disk.available"].value == 100 * 4096
    assert result.metrics["disk.inodes.available"].value == 60
    assert not [name for name in result.metrics if name.endswith("reserve")]
    assert str(workspace) in result.metrics["disk.available"].source
    assert "volume:" in result.metrics["disk.available"].scope


def test_a_workspace_root_that_does_not_exist_yet_is_measured_on_its_nearest_existing_parent(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    mounted = tmp_path / "data"
    mounted.mkdir()

    result, _ = LinuxSampler(proc, group, workspace=mounted / "t3-workspaces" / "t3-teatree").read(1200, (0, 0))

    assert {"disk.available", "disk.total", "disk.block"} <= result.metrics.keys()
    assert str(mounted.resolve()) in result.metrics["disk.available"].source


def test_swap_rates_use_counter_deltas_not_swap_occupancy(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "vmstat").write_text("pswpin 160\npswpout 320\n")
    sampler = LinuxSampler(proc, group, previous_swap=(100, 200, 1190))
    result, _ = sampler.read(1200, (0, 0))
    assert "swap.in" in result.metrics
    assert result.metrics["swap.in"].value == 6
    assert result.metrics["swap.out"].value == 12
    assert result.metrics["swap.in"].source == str(proc / "vmstat")


def test_pressure_files_carry_the_kernels_own_trend_when_it_reports_one(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    # A measured reading, /proc/pressure/cpu.
    (proc / "pressure/cpu").write_text(
        "some avg10=26.64 avg60=14.47 avg300=11.82 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cpu.some.avg60"].value == pytest.approx(14.47)
    assert result.metrics["cpu.some.avg300"].value == pytest.approx(11.82)
    assert result.metrics["cpu.some.avg60"].source == str(proc / "pressure/cpu")
    assert result.metrics["cgroup.cpu.some"].value == pytest.approx(61.5)
    assert "read-error" not in result.metrics


def test_a_pressure_file_without_its_trend_averages_is_unreadable(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "pressure/cpu").write_text("some avg10=26.64 avg60=14.47 total=1\nfull avg10=0.00 avg60=0.00 total=0\n")
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert "read-error" in result.metrics  # a missing avg300 must never read as a calm trend


def test_the_worker_cgroup_io_pressure_is_read_beside_the_host(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (group / "io.pressure").write_text(
        "some avg10=12.5 avg60=3 avg300=1 total=0\nfull avg10=9.0 avg60=2 avg300=1 total=0\n"
    )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.io.some"].value == pytest.approx(12.5)
    assert result.metrics["cgroup.io.full"].value == pytest.approx(9.0)
    assert result.metrics["cgroup.io.some"].source == str(group / "io.pressure")


def test_the_process_own_child_cgroup_is_read_when_the_mount_root_has_its_own_limits(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (group / "cpu.max").write_text("max 100000\n")  # an unlimited parent at the mount root
    (group / "memory.max").write_text("max\n")
    child = group / "worker"
    child.mkdir()
    (child / "cpu.max").write_text("200000 100000\n")
    (child / "memory.max").write_text(str(4 * 1024**3) + "\n")
    (child / "memory.current").write_text(str(4 * 1024**3 - 1024**2) + "\n")
    for name in ("cpu.pressure", "memory.pressure", "io.pressure"):
        (child / name).write_text("some avg10=1 avg60=1 avg300=1 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n")
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.cpu.limit"].value == 2
    assert result.metrics["cgroup.memory.available"].value == pytest.approx(1 / 1024)
    assert str(child) in result.metrics["cgroup.memory.total"].source


def test_a_limit_on_an_ancestor_cgroup_binds_although_the_own_cgroup_is_unlimited(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "self/cgroup").write_text("0::/worker/agent\n")
    worker = group / "worker"
    agent = worker / "agent"
    agent.mkdir(parents=True)
    (worker / "cpu.max").write_text("400000 100000\n")
    (worker / "memory.max").write_text(str(16 * 1024**3) + "\n")
    (worker / "memory.current").write_text(str(16 * 1024**3 - 1024**2) + "\n")
    (agent / "cpu.max").write_text("max 100000\n")
    (agent / "memory.max").write_text("max\n")
    for directory in (worker, agent):
        for name in ("cpu.pressure", "memory.pressure", "io.pressure"):
            (directory / name).write_text(
                "some avg10=1 avg60=1 avg300=1 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
            )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.cpu.limit"].value == 4
    assert result.metrics["cgroup.memory.available"].value == pytest.approx(1 / 1024)
    assert str(worker / "memory.max") == result.metrics["cgroup.memory.total"].source


def test_the_tightest_limited_ancestor_binds_not_the_nearest(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "self/cgroup").write_text("0::/box/worker\n")
    box = group / "box"
    worker = box / "worker"
    worker.mkdir(parents=True)
    # The worker has 15 GiB free under its own 16 GiB limit; the box above it has 1 MiB left of 32 GiB.
    (worker / "cpu.max").write_text("800000 100000\n")
    (worker / "memory.max").write_text(str(16 * 1024**3) + "\n")
    (worker / "memory.current").write_text(str(1 * 1024**3) + "\n")
    (box / "cpu.max").write_text("200000 100000\n")
    (box / "memory.max").write_text(str(32 * 1024**3) + "\n")
    (box / "memory.current").write_text(str(32 * 1024**3 - 1024**2) + "\n")
    for directory in (box, worker):
        for name in ("cpu.pressure", "memory.pressure", "io.pressure"):
            (directory / name).write_text(
                "some avg10=1 avg60=1 avg300=1 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
            )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.cpu.limit"].value == 2  # the box's 2 cores, not the worker's 8
    assert result.metrics["cgroup.memory.available"].value == pytest.approx(1 / 1024)
    assert str(box / "memory.max") == result.metrics["cgroup.memory.total"].source


def test_this_process_own_io_pressure_is_read_when_the_cpu_limit_binds_at_a_parent(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "self/cgroup").write_text("0::/box/worker\n")
    box = group / "box"
    worker = box / "worker"
    worker.mkdir(parents=True)
    (box / "cpu.max").write_text("200000 100000\n")
    (box / "memory.max").write_text("max\n")
    (worker / "cpu.max").write_text("max 100000\n")
    (worker / "memory.max").write_text("max\n")
    calm = "some avg10=0 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    for name in ("cpu.pressure", "memory.pressure", "io.pressure"):
        (box / name).write_text(calm)
        (worker / name).write_text(calm)
    (worker / "io.pressure").write_text(
        "some avg10=100 avg60=90 avg300=80 total=0\nfull avg10=100 avg60=90 avg300=80 total=0\n"
    )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.cpu.limit"].value == 2
    assert result.metrics["cgroup.io.some"].value == 100
    assert result.metrics["cgroup.io.some"].source == str(worker / "io.pressure")


def cgroup_memory(group: Path, *, maximum: int, current: int, **stat: float) -> None:
    (group / "memory.max").write_text(f"{int(maximum)}\n")
    (group / "memory.current").write_text(f"{int(current)}\n")
    (group / "memory.stat").write_text("".join(f"{key} {int(size)}\n" for key, size in stat.items()))


def admission(
    proc: Path,
    group: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    running: int = 0,
    volume: SimpleNamespace | None = None,
) -> Decision:
    """The decision for one idle host (so only the group's memory can hold it) with a 4-core worker cgroup."""
    (proc / "stat").write_text("cpu  100 0 100 9800 0 0 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16)))
    (group / "cpu.max").write_text("400000 100000\n")
    free = volume or SimpleNamespace(f_frsize=4096, f_blocks=10**7, f_bfree=5 * 10**6, f_bavail=5 * 10**6, f_files=0)
    monkeypatch.setattr(os, "statvfs", lambda _path: free)
    sample, _ = LinuxSampler(proc, group, workspace=group, previous_swap=(0, 0, 1140)).read(1200, (0, 0))
    sample.metrics["tasks.running"] = Metric(running, "Task.live", 1200, "host")
    context = AdmissionContext(now=1200, running=running, slots=4, previous=2, changed_at=0, settle_seconds=60)
    return decide([sample], context)


def test_where_every_run_is_a_pod_the_worker_s_own_memory_limit_is_not_judged_but_its_stalls_are(
    tmp_path: Path,
) -> None:
    proc, group = proc_tree(tmp_path)

    result, _ = LinuxSampler(proc, group, workspace=tmp_path, runs_in_pods=True).read(1200, (0, 0))

    assert not {"cgroup.memory.total", "cgroup.memory.available"} & set(result.metrics)
    assert {"cgroup.memory.some", "cgroup.memory.full", "memory.available"} <= set(result.metrics)
    assert "read-error" not in result.metrics


def test_reclaimable_cache_and_slab_count_as_available_group_memory(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(
        group,
        maximum=24 * GIB,
        current=17 * GIB,
        anon=1.5 * GIB,
        active_file=0.5 * GIB,
        inactive_file=12 * GIB,
        slab_reclaimable=3 * GIB,
    )
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.memory.total"].value == 24
    assert result.metrics["cgroup.memory.available"].value == 22  # 24 - (17 - 12 - 3): active file stays used
    assert result.metrics["cgroup.memory.available"].source == str(group / "memory.current")
    assert result.metrics["cgroup.cpu.limit"].value == 15  # the CPU reading is untouched by the memory credit
    assert result.metrics["cgroup.cpu.some"].value == pytest.approx(61.5)
    assert result.metrics["cgroup.cpu.full"].value == 26
    assert "read-error" not in result.metrics


def test_a_group_holding_mostly_reclaimable_cache_keeps_its_seats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(
        group,
        maximum=24 * GIB,
        current=17 * GIB,
        anon=1.5 * GIB,
        active_file=0.5 * GIB,
        inactive_file=12 * GIB,
        slab_reclaimable=3 * GIB,
    )
    decision = admission(proc, group, monkeypatch)
    assert decision.inputs["cgroup.memory.available"]["value"] == 22
    assert decision.inputs["cgroup.memory.available"]["danger"] == 18  # a quarter of 24 GiB for each of the 3 seats
    assert not decision.hold
    assert decision.count == 2


def test_a_group_full_of_cache_is_not_a_peril_that_sheds_every_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(
        group,
        maximum=17 * GIB,
        current=17 * GIB - 30 * MIB,  # 30 MiB free by memory.current alone
        anon=1.5 * GIB,
        active_file=0.5 * GIB,
        inactive_file=12 * GIB,
        slab_reclaimable=3 * GIB,
    )
    decision = admission(proc, group, monkeypatch)
    assert "cgroup.memory.available" not in decision.reason
    assert decision.count == 2
    assert not decision.hold


def test_memory_really_in_use_still_holds_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(
        group,
        maximum=24 * GIB,
        current=23.5 * GIB,
        anon=20 * GIB,
        active_file=2 * GIB,  # active file pages are not credited: they come back only under real pressure
        inactive_file=1 * GIB,
        slab_reclaimable=0.4 * GIB,
    )
    decision = admission(proc, group, monkeypatch)
    assert decision.inputs["cgroup.memory.available"]["value"] == pytest.approx(1.9, abs=0.01)
    assert decision.reason == "peril: cgroup.memory.available"
    assert decision.hold
    assert decision.count == 0


def test_the_binding_cgroup_is_judged_by_its_memory_net_of_reclaimable_cache(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "self/cgroup").write_text("0::/box/worker\n")
    (group / "cpu.max").write_text("max 100000\n")  # an unlimited mount root
    (group / "memory.max").write_text("max\n")
    box = group / "box"
    worker = box / "worker"
    worker.mkdir(parents=True)
    calm = "some avg10=1 avg60=1 avg300=1 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    for directory in (box, worker):
        (directory / "cpu.max").write_text("800000 100000\n")
        for name in ("cpu.pressure", "memory.pressure", "io.pressure"):
            (directory / name).write_text(calm)
    # The box above is full by memory.current, all of it cache; the worker really has 15 GiB left, which is less.
    cgroup_memory(box, maximum=32 * GIB, current=32 * GIB - MIB, inactive_file=30 * GIB)
    cgroup_memory(worker, maximum=16 * GIB, current=1 * GIB, anon=1 * GIB)
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.memory.total"].source == str(worker / "memory.max")
    assert result.metrics["cgroup.memory.available"].value == 15


def test_an_unreadable_memory_stat_credits_nothing(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=24 * GIB, current=17 * GIB, inactive_file=15 * GIB)
    (group / "memory.stat").unlink()
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.memory.available"].value == 7
    assert "read-error" not in result.metrics


BLOCK = 4096
FREE_TO_A_NON_ROOT_USER = 9 * GIB // BLOCK
RESERVED_FOR_ROOT = 10 * GIB // BLOCK


def volume(available: int, *, inodes: int | None = None) -> SimpleNamespace:
    """A 200 GiB volume reserving 10 GiB and 1000 inodes for root, with *available* for other users."""
    return SimpleNamespace(
        f_frsize=BLOCK,
        f_blocks=200 * GIB // BLOCK,
        f_bfree=available + RESERVED_FOR_ROOT,
        f_bavail=available,
        f_files=0 if inodes is None else 10**6,
        f_ffree=0 if inodes is None else inodes + 1000,
        f_favail=0 if inodes is None else inodes,
    )


def test_the_disk_floor_counts_the_reserve_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=24 * GIB, current=1 * GIB)

    # f_bavail already leaves the 10 GiB for root out: 9 GiB is what the agents have, and it is no peril.
    decision = admission(proc, group, monkeypatch, volume=volume(FREE_TO_A_NON_ROOT_USER))

    assert decision.inputs["disk.available"]["value"] == 9 * GIB
    assert decision.inputs["disk.available"]["danger"] == MINIMUM_FREE_BYTES
    assert "disk.available" not in decision.reason
    assert not decision.hold


@pytest.mark.parametrize("available", [0, 1])
def test_a_volume_with_at_most_one_free_block_for_a_non_root_user_is_peril(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available: int
) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=24 * GIB, current=1 * GIB)

    decision = admission(proc, group, monkeypatch, running=2, volume=volume(available))

    assert decision.reason == "peril: disk.available"
    assert decision.hold


def test_the_inode_floor_counts_the_reserve_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=24 * GIB, current=1 * GIB)

    # 500,000 inodes are free to a non-root user and 1000 more are kept for root.
    decision = admission(proc, group, monkeypatch, volume=volume(FREE_TO_A_NON_ROOT_USER, inodes=500_000))

    assert decision.inputs["disk.inodes.available"]["danger"] == MINIMUM_FREE_INODES
    assert "disk.inodes.available" not in decision.reason
    assert not decision.hold


def test_a_volume_with_no_free_inode_left_for_a_non_root_user_is_peril(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=24 * GIB, current=1 * GIB)

    decision = admission(proc, group, monkeypatch, running=2, volume=volume(FREE_TO_A_NON_ROOT_USER, inodes=0))

    assert decision.reason == "peril: disk.inodes.available"


def pool_tree(root: Path, *, current: float, oom_kill: int = 0, **stat: float) -> Path:
    """The cgroup that holds the worker and every agent slot, as the worker sees it through a read-only mount."""
    pool = root / "pool"
    pool.mkdir(exist_ok=True)
    cgroup_memory(pool, maximum=58 * GIB, current=current, **stat)
    (pool / "memory.events").write_text(f"low 0\nhigh 0\nmax 929218\noom {oom_kill}\noom_kill {oom_kill}\n")
    (pool / "memory.pressure").write_text(
        "some avg10=0.00 avg60=0 avg300=0 total=0\nfull avg10=0.00 avg60=0 avg300=0 total=0\n"
    )
    return pool


def pool_sample(proc: Path, group: Path, pool: Path, now: float, *, running: int = 2) -> Sample:
    (proc / "stat").write_text("cpu  100 0 100 9800 0 0 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16)))
    sampler = LinuxSampler(proc, group, workspace=group, previous_swap=(0, 0, now - 60), pool=pool)
    sample, _ = sampler.read(now, (0, 0))
    sample.metrics["tasks.running"] = Metric(running, "Task.live", now, "host")
    return sample


def pool_decision(samples: list[Sample], *, running: int = 2) -> Decision:
    now = samples[-1].at
    return decide(
        samples, AdmissionContext(now=now, running=running, slots=15, previous=2, changed_at=0, settle_seconds=60)
    )


def test_the_pool_that_holds_the_slots_is_the_memory_the_governor_judges(tmp_path: Path) -> None:
    """The worker's own cgroup holds 4 of its 58 GiB and reads healthy; the pool it shares with the slots is full."""
    proc, group = proc_tree(tmp_path)
    cgroup_memory(group, maximum=58 * GIB, current=4 * GIB)
    pool = pool_tree(tmp_path, current=57 * GIB, anon=56 * GIB)
    decision = pool_decision([pool_sample(proc, group, pool, 1200)])
    assert decision.inputs["cgroup.memory.total"]["source"] == str(pool / "memory.max")
    assert decision.inputs["cgroup.memory.available"]["value"] == pytest.approx(1)
    assert decision.reason == "peril: cgroup.memory.available"
    assert decision.hold


def test_a_kill_for_memory_in_the_pool_holds_new_seats_for_the_window(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    before = pool_sample(proc, group, pool_tree(tmp_path, current=4 * GIB, oom_kill=2), 1140)
    after = pool_sample(proc, group, pool_tree(tmp_path, current=4 * GIB, oom_kill=3), 1200)
    decision = pool_decision([before, after])
    assert decision.reason == "holding: cgroup.memory.oom, cgroup.memory.oom_kill"
    assert decision.hold
    assert decision.count == 2
    assert decision.inputs["cgroup.memory.oom_kill"] | {"age": 0} == {
        "value": 3,
        "danger": 2,
        "source": str(tmp_path / "pool/memory.events"),
        "scope": "cgroup:boot-one:/worker",
        "age": 0,
    }


def test_a_pool_whose_kill_count_stands_still_admits(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB, oom_kill=2)
    decision = pool_decision([pool_sample(proc, group, pool, 1140), pool_sample(proc, group, pool, 1200)])
    assert decision.reason == "headroom"
    assert not decision.hold
    assert decision.count == 2 + ADMISSION_STEP


def test_a_kill_counted_before_the_window_no_longer_holds(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    before = pool_sample(proc, group, pool_tree(tmp_path, current=4 * GIB, oom_kill=2), 1140)
    after = pool_sample(proc, group, pool_tree(tmp_path, current=4 * GIB, oom_kill=3), 1140 + WINDOW_SECONDS + 1)
    assert not pool_decision([before, after]).hold


@pytest.mark.parametrize("missing", ["memory.max", "memory.current", "memory.events", "memory.pressure"])
def test_a_declared_pool_that_cannot_be_read_closes_admission(tmp_path: Path, missing: str) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB)
    (pool / missing).unlink()
    decision = pool_decision([pool_sample(proc, group, pool, 1200)])
    assert decision.reason == "metrics-unavailable"
    assert decision.hold


def test_a_declared_pool_without_a_limit_closes_admission(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB)
    (pool / "memory.max").write_text("max\n")
    assert pool_decision([pool_sample(proc, group, pool, 1200)]).reason == "metrics-unavailable"


@pytest.mark.parametrize("missing", ["memory.max", "memory.current", "memory.events", "memory.pressure"])
def test_a_declared_pool_that_cannot_be_read_raises_the_unmeasured_admission_alert(
    tmp_path: Path, missing: str
) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB)
    (pool / missing).unlink()
    with patch("teatree.core.admission_hooks.report") as alert:
        pool_sample(proc, group, pool, 1200)
    alert.assert_called_once_with(ReportKind.ADMISSION_UNMEASURED, subject=f"pool cgroup {pool}", summary="")


def test_a_declared_pool_without_a_limit_raises_the_unmeasured_admission_alert(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB)
    (pool / "memory.max").write_text("max\n")
    with patch("teatree.core.admission_hooks.report") as alert:
        pool_sample(proc, group, pool, 1200)
    alert.assert_called_once_with(ReportKind.ADMISSION_UNMEASURED, subject=f"pool cgroup {pool}", summary="")


def test_a_readable_pool_raises_no_alert(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    pool = pool_tree(tmp_path, current=4 * GIB)
    with patch("teatree.core.admission_hooks.report") as alert:
        pool_sample(proc, group, pool, 1200)
    alert.assert_not_called()


def test_the_kill_counters_of_a_cgroup_have_one_reader() -> None:
    source = Path(__file__).resolve().parents[2] / "src/teatree"
    readers = {str(path.relative_to(source)) for path in source.rglob("*.py") if "memory.events" in path.read_text()}
    assert readers == {"utils/ram_scope.py"}


@pytest.mark.parametrize("setting", [POOL_CGROUP_SETTING, HOST_PROC_SETTING, CGROUP_ROOT_SETTING])
def test_each_host_setting_is_named_in_one_module(setting: str) -> None:
    source = Path(__file__).resolve().parents[2] / "src/teatree"
    named = {str(path.relative_to(source)) for path in source.rglob("*.py") if f'"{setting}"' in path.read_text()}
    assert named == {"core/admission/measured_host.py"}


@pytest.mark.parametrize(
    ("missing", "retained"),
    [
        ("pressure/cpu", "io.some"),
        ("stat", "memory.available"),
        ("meminfo", "load"),
        ("loadavg", "cgroup.memory.available"),
        ("self/cgroup", "swap.in.total"),
    ],
)
def test_a_failed_probe_preserves_independent_observations(tmp_path: Path, missing: str, retained: str) -> None:
    proc, group = proc_tree(tmp_path)
    sampler = LinuxSampler(proc, group, workspace=tmp_path, previous_swap=(0, 0, 1140))
    healthy, _ = sampler.read(1200, (0, 0))
    (proc / missing).unlink()
    partial, _ = sampler.read(1200, (0, 0))
    partial.metrics["tasks.running"] = Metric(4, "Task.live", 1200, "host")
    assert partial.metrics[retained] == healthy.metrics[retained]
    assert not partial.valid(1200)


def test_unreadable_cgroup_cpu_pressure_retains_its_independent_memory_reading(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (group / "cpu.pressure").unlink()
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["cgroup.memory.available"].value == 12
    assert result.metrics["read-error"].source == str(group / "cpu.pressure")


def test_a_malformed_memory_file_keeps_the_other_host_readings(tmp_path: Path) -> None:
    proc, group = proc_tree(tmp_path)
    (proc / "meminfo").write_bytes(b"\xff")
    result, _ = LinuxSampler(proc, group, workspace=tmp_path).read(1200, (0, 0))
    assert result.metrics["load"].value == pytest.approx(42.7)
    assert result.metrics["read-error"].source == str(proc / "meminfo")
