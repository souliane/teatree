import os
import re
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from teatree.box_probe import box_pressure_evidence
from teatree.core.models import SelfImproveFiring, Ticket
from teatree.core.telemetry import admission_schema
from teatree.loop.self_improve import ActionRung, DetectorReport, run_action_ladder
from teatree.utils import ram_scope
from teatree.utils.singleton import WORKER_SINGLETON, default_pid_path

REAL_RAM_HEADROOM = ram_scope.read_ram_headroom
MIB = 1024 * 1024
PAGE_BYTES = os.sysconf("SC_PAGE_SIZE")
CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
UPTIME_S = 900_000
HOST_CORES = os.cpu_count()
WORKER_PID = os.getpid()
TOKEN = "glpat-" + "x" * 20
TICKET_DIR = "/home/factory/workspace/t3-workspaces/t3-teatree/{}/example-factory"
THIS_TICKET = "170-fix-ram-pressure-ticket-carries-box-memory"
OTHER_TICKET = "160-fix-claims-stale-drive-marker"
PROBE_CAUSES = frozenset({"cgroup-memory-unreadable", "ram-unreadable", "disk-unreadable"})


@dataclass(frozen=True)
class Cpu:
    user_s: int = 0
    system_s: int = 0
    child_user_s: int = 0
    child_system_s: int = 0

    @property
    def ticks(self) -> list[str]:
        seconds = (self.user_s, self.system_s, self.child_user_s, self.child_system_s)
        return [str(second * CLOCK_TICKS) for second in seconds]


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    comm: str
    rss_mib: int
    age_s: int = 60
    cwd: str | None = None
    cmdline: str = ""
    cpu: Cpu = Cpu()


WORKER = Proc(WORKER_PID, 1, "t3", 360, age_s=10_000, cwd="/src", cpu=Cpu(900, 100))
AGENT = Proc(4001, WORKER_PID, "claude", 320, age_s=3_600, cwd=TICKET_DIR.format(THIS_TICKET), cpu=Cpu(1_500, 300))
AGENT_SHELL = Proc(4002, 4001, "bash", 4, cwd=TICKET_DIR.format(THIS_TICKET), cmdline=f"bash -c TOKEN={TOKEN}")
AGENT_TEST_RUN = Proc(4003, 4002, "pytest", 295, age_s=125, cwd=TICKET_DIR.format(THIS_TICKET), cpu=Cpu(100, 25))
ORPHAN_MATRIX = Proc(
    5001,
    1,
    "python",
    610,
    age_s=3 * 3600 + 12 * 60,
    cwd=TICKET_DIR.format(OTHER_TICKET),
    cmdline=f"python -c token={TOKEN}",
    cpu=Cpu(10_000, 3_040, 8_000, 2_000),
)
ORPHAN_IN_TMP = Proc(5002, 1, "node", 90, age_s=45, cwd="/tmp/t160_matrix/run3/deep")
KERNEL_THREAD = Proc(2, 0, "kthreadd", 0)
FLEET = (WORKER, AGENT, AGENT_SHELL, AGENT_TEST_RUN, ORPHAN_MATRIX, ORPHAN_IN_TMP, KERNEL_THREAD)
NEIGHBOUR_TICKS = "777"  # the stat fields either side of utime..cstime: a misaligned slice reads them
LOADED_CPU_STAT = "usage_usec 123\nnr_periods 12345\nnr_throttled 678\nthrottled_usec 9012345\n"


def _stat_line(proc: Proc) -> str:
    start_ticks = (UPTIME_S - proc.age_s) * CLOCK_TICKS
    rss_pages = proc.rss_mib * MIB // PAGE_BYTES
    fields = [
        "S",
        str(proc.ppid),
        *["0"] * 8,
        NEIGHBOUR_TICKS,
        *proc.cpu.ticks,
        NEIGHBOUR_TICKS,
        *["0"] * 3,
        str(start_ticks),
        "0",
        str(rss_pages),
        *["0"] * 28,
    ]
    return f"{proc.pid} ({proc.comm}) {' '.join(fields)}\n"


class StagedBox:
    def __init__(self, root: Path) -> None:
        self.proc_root = root / "proc"
        self.cgroup = root / "cgroup"
        self.meminfo = root / "meminfo"
        self.proc_root.mkdir()
        self.cgroup.mkdir()
        (self.proc_root / "uptime").write_text(f"{UPTIME_S}.00 1234.00\n", encoding="utf-8")
        (self.proc_root / "loadavg").write_text("28.10 25.40 24.50 27/715 1549656\n", encoding="utf-8")
        self.stage_cpu(max_line="750000 100000", stat=LOADED_CPU_STAT)
        self.stage_cgroup(cap_mib=24_576, current_mib=13_312)
        self.stage_host(4_710)
        self.drifted_current_mib: int | None = None
        self.current_lookups = 0

    def stage_cpu(self, *, max_line: str, stat: str) -> None:
        (self.cgroup / "cpu.max").write_text(f"{max_line}\n", encoding="utf-8")
        (self.cgroup / "cpu.stat").write_text(stat, encoding="utf-8")

    def stage_host(self, available_mib: int) -> None:
        self.meminfo.write_text(
            f"MemTotal: {64 * 1024 * 1024} kB\nMemAvailable: {available_mib * 1024} kB\n", encoding="utf-8"
        )

    def stage_cgroup(self, *, cap_mib: int | None, current_mib: int | None = 0) -> None:
        (self.cgroup / "memory.max").write_text("max\n" if cap_mib is None else f"{cap_mib * MIB}\n", encoding="utf-8")
        self.stage_current(current_mib)
        stat = {"anon": 3_100, "shmem": 200, "active_file": 1_000, "inactive_file": 4_900, "slab_reclaimable": 100}
        (self.cgroup / "memory.stat").write_text(
            "".join(f"{key} {mib * MIB}\n" for key, mib in stat.items()), encoding="utf-8"
        )

    def stage_current(self, current_mib: int | None) -> None:
        current = self.cgroup / "memory.current"
        if current_mib is None:
            current.unlink(missing_ok=True)
        else:
            current.write_text(f"{current_mib * MIB}\n", encoding="utf-8")

    def add(self, proc: Proc) -> None:
        directory = self.proc_root / str(proc.pid)
        directory.mkdir()
        (directory / "stat").write_text(_stat_line(proc), encoding="utf-8")
        (directory / "cmdline").write_text(proc.cmdline.replace(" ", "\0"), encoding="utf-8")
        (directory / "environ").write_text(f"API_TOKEN={TOKEN}\0", encoding="utf-8")
        if proc.cwd is not None:
            (directory / "cwd").symlink_to(proc.cwd)

    def cgroup_file(self, filename: str, *, version: int = 2, **_unused: str) -> Path:
        if version != 2:
            raise OSError
        if filename == "memory.current":
            self.current_lookups += 1
            if self.current_lookups > 1 and self.drifted_current_mib is not None:
                self.stage_current(self.drifted_current_mib)
        return self.cgroup / filename


@pytest.fixture
def box(tmp_path: Path) -> Iterator[StagedBox]:
    staged = StagedBox(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        # the suite pins the machine reading; this block is about reading the staged files, so it reads them
        stack.enter_context(patch.object(ram_scope, "read_ram_headroom", REAL_RAM_HEADROOM))
        stack.enter_context(patch.object(box_pressure_evidence, "PROC_ROOT", staged.proc_root))
        stack.enter_context(patch("teatree.utils.singleton.DATA_DIR", data_dir))
        stack.enter_context(patch("teatree.utils.ram_scope.cgroup_file", staged.cgroup_file))
        stack.enter_context(patch("teatree.utils.ram_probe.cgroup_file", staged.cgroup_file))
        stack.enter_context(patch("teatree.utils.ram_probe._MEMINFO_PATH", str(staged.meminfo)))
        default_pid_path(WORKER_SINGLETON).write_text(f"{WORKER_PID}\n", encoding="utf-8")
        for proc in FLEET:
            staged.add(proc)
        yield staged


def _report(cause: str, *, state_hash: str = "first", detector: str = "pressure_incident") -> DetectorReport:
    return DetectorReport(
        detector=detector,
        dedup_key=f"{detector}::{cause}",
        state_hash=state_hash,
        severity="warn",
        max_rung=ActionRung.TICKET,
        requested_rung=ActionRung.TICKET,
        summary=f"176 pressure admissions in 30 min share cause {cause} (peak 2.65)",
        payload={"cause": cause, "suggested_action": f"Inspect {cause}."},
    )


def _ticket_context(report: DetectorReport) -> str:
    result = run_action_ladder(report)
    assert result is not None
    assert result.rung == ActionRung.TICKET
    return Ticket.objects.get(pk=result.firing.ticket_id).context


def _scope_lines(context: str) -> list[str]:
    return [
        line for line in context.splitlines() if line.startswith(("- governor", "- host MemAvailable", "- cgroup: "))
    ]


@dataclass(frozen=True)
class ScopeCase:
    cap_mib: int | None
    current_mib: int | None
    host_mib: int
    governor_line: str
    host_line: str
    cgroup_line: str


@dataclass(frozen=True)
class DriftCase:
    first_current_mib: int
    drifted_current_mib: int
    governor_line: str
    cgroup_line: str


def test_no_cause_the_detector_can_name_but_memory_swap_and_load_gets_a_block(box: StagedBox) -> None:
    # literal, not RAM_CAUSES: a widened set must not drop out of its own check
    other_causes = (admission_schema._ADMISSION_CAUSES | PROBE_CAUSES) - {"memory", "swap", "load"}

    assert sorted(cause for cause in other_causes if box_pressure_evidence.ticket_evidence(_report(cause))) == []


def _load_lines(context: str) -> list[str]:
    return [line for line in context.splitlines() if line.startswith(("- load average", "- cgroup cpu."))]


def _ranked_pids(context: str) -> list[int]:
    return [int(pid) for pid in re.findall(r"pid (\d+) ppid", context)]


def test_processes_tied_on_average_cpu_rank_by_pid() -> None:
    tied = (
        box_pressure_evidence.ProcessRow(pid, 1, 600, MIB, 60.0, "tied", "-", attached=False) for pid in (30, 10, 20)
    )
    scan = box_pressure_evidence.ProcessScan(rows=tuple(tied), unreadable=(), worker_known=True)

    assert _ranked_pids("\n".join(scan.render_cpu())) == [10, 20, 30]


class TestPressureFindingEvidence:
    @pytest.mark.django_db
    def test_a_memory_ticket_carries_the_box_memory_at_firing(self, box: StagedBox) -> None:
        context = _ticket_context(_report("memory"))

        assert context.startswith(
            "Self-improvement finding: 176 pressure admissions in 30 min share cause memory (peak 2.65)\n"
            "Dedup key: pressure_incident::memory\n"
            "Suggested action: Inspect memory."
        )
        assert _scope_lines(context) == [
            "- governor figure: 4710 MiB (binding scope: host)",
            "- host MemAvailable: 4710 MiB",
            "- cgroup: cap 24576 MiB, box-scoped, headroom not below host 4710 MiB, or unreadable",
        ]
        assert "anon 3100, shmem 200, active_file 1000, inactive_file 4900, slab_reclaimable 100" in context
        assert "processes: 6 with RSS, 1679 MiB total; 2 detached, 700 MiB" in context

    @pytest.mark.django_db
    def test_the_top_processes_name_age_rss_slug_and_whether_an_agent_owns_them(self, box: StagedBox) -> None:
        context = _ticket_context(_report("memory"))

        assert (
            "pid 5001 ppid 1 age 3h12m rss 610 MiB python t3-teatree/160-fix-claims-stale-drive-marker detached"
            in context
        )
        assert f"pid 4003 ppid 4002 age 2m rss 295 MiB pytest t3-teatree/{THIS_TICKET} attached" in context
        assert f"pid 4001 ppid {WORKER_PID} age 1h00m rss 320 MiB claude t3-teatree/{THIS_TICKET} attached" in context
        assert "pid 5002 ppid 1 age 45s rss 90 MiB node tmp/t160_matrix detached" in context

    @pytest.mark.django_db
    def test_the_top_processes_are_ordered_by_rss_and_bounded(self, box: StagedBox) -> None:
        for pid in range(6000, 6020):
            box.add(Proc(pid, 1, "filler", 1 + pid - 6000))

        context = _ticket_context(_report("memory"))

        ranked = [int(pid) for pid in re.findall(r"pid (\d+) ppid", context)]
        assert ranked == [5001, WORKER_PID, AGENT.pid, AGENT_TEST_RUN.pid, ORPHAN_IN_TMP.pid, 6019, 6018, 6017]
        assert "processes: 26 with RSS" in context

    @pytest.mark.django_db
    def test_no_command_line_token_or_absolute_path_reaches_the_ticket(self, box: StagedBox) -> None:
        context = _ticket_context(_report("memory"))

        assert TOKEN not in context
        assert "/home/factory" not in context
        assert "/t160_matrix/run3" not in context

    @pytest.mark.django_db
    def test_a_process_outside_every_agent_tree_is_detached_and_counted(self, box: StagedBox) -> None:
        box.add(Proc(5003, ORPHAN_MATRIX.pid, "python", 40, cwd=TICKET_DIR.format(OTHER_TICKET)))

        context = _ticket_context(_report("memory"))

        assert "processes: 7 with RSS, 1719 MiB total; 3 detached, 740 MiB" in context

    @pytest.mark.django_db
    def test_a_parent_loop_from_a_pid_reused_mid_scan_is_detached_not_a_hang(self, box: StagedBox) -> None:
        box.add(Proc(9001, 9002, "loopa", 5, cwd="/"))
        box.add(Proc(9002, 9001, "loopb", 5, cwd="/"))

        context = _ticket_context(_report("memory"))

        assert "pid 9001 ppid 9002 age 1m rss 5 MiB loopa - detached" in context
        assert "pid 9002 ppid 9001 age 1m rss 5 MiB loopb - detached" in context

    @pytest.mark.django_db
    def test_without_a_readable_worker_pid_only_agent_clis_attach_and_the_note_says_so(self, box: StagedBox) -> None:
        default_pid_path(WORKER_SINGLETON).unlink()

        context = _ticket_context(_report("memory"))

        assert "worker pid unreadable: only the claude CLI counts as attached" in context
        assert f"pid 4003 ppid 4002 age 2m rss 295 MiB pytest t3-teatree/{THIS_TICKET} attached" in context
        assert f"pid {WORKER_PID} ppid 1 age 2h46m rss 360 MiB t3 - detached" in context

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "case",
        [
            pytest.param(
                ScopeCase(
                    24_576,
                    22_000,
                    9_000,
                    "governor figure: 7576 MiB (binding scope: cgroup)",
                    "host MemAvailable: 9000 MiB",
                    "cgroup: cap 24576 MiB, box-scoped, headroom 7576 MiB",
                ),
                id="cgroup-binds",
            ),
            pytest.param(
                ScopeCase(
                    2_048,
                    1_500,
                    8_500,
                    "governor figure: 8500 MiB (binding scope: host)",
                    "host MemAvailable: 8500 MiB",
                    "cgroup: cap 2048 MiB, not box-scoped, headroom 2048 MiB",
                ),
                id="sidecar",
            ),
            pytest.param(
                ScopeCase(
                    None,
                    0,
                    8_000,
                    "governor figure: 8000 MiB (binding scope: host)",
                    "host MemAvailable: 8000 MiB",
                    "cgroup: no cap read",
                ),
                id="uncapped",
            ),
            pytest.param(
                ScopeCase(
                    20_480,
                    18_000,
                    0,
                    "governor figure: 7480 MiB (binding scope: cgroup)",
                    "host MemAvailable: unreadable",
                    "cgroup: cap 20480 MiB, box-scoped, headroom 7480 MiB",
                ),
                id="host-unreadable",
            ),
            pytest.param(
                ScopeCase(
                    20_480,
                    None,
                    0,
                    "governor figure: unreadable (binding scope: host)",
                    "host MemAvailable: unreadable",
                    "cgroup: cap 20480 MiB, box-scoped, headroom unreadable",
                ),
                id="nothing-readable",
            ),
        ],
    )
    def test_the_block_names_which_scope_the_governor_figure_came_from(self, box: StagedBox, case: ScopeCase) -> None:
        box.stage_cgroup(cap_mib=case.cap_mib, current_mib=case.current_mib)
        box.stage_host(case.host_mib)

        assert _scope_lines(_ticket_context(_report("memory"))) == [
            f"- {case.governor_line}",
            f"- {case.host_line}",
            f"- {case.cgroup_line}",
        ]

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "case",
        [
            pytest.param(
                DriftCase(
                    22_000,
                    13_312,
                    "governor figure: 7576 MiB (binding scope: cgroup)",
                    "cgroup: cap 24576 MiB, box-scoped, headroom 7576 MiB",
                ),
                id="cgroup-binds-then-frees",
            ),
            pytest.param(
                DriftCase(
                    13_312,
                    22_000,
                    "governor figure: 9000 MiB (binding scope: host)",
                    "cgroup: cap 24576 MiB, box-scoped, headroom not below host 9000 MiB, or unreadable",
                ),
                id="host-binds-then-cgroup-fills",
            ),
        ],
    )
    def test_the_scope_label_and_the_cgroup_line_describe_the_one_reading_the_governor_figure_came_from(
        self, box: StagedBox, case: DriftCase
    ) -> None:
        box.stage_cgroup(cap_mib=24_576, current_mib=case.first_current_mib)
        box.stage_host(9_000)
        box.drifted_current_mib = case.drifted_current_mib

        context = _ticket_context(_report("memory"))

        assert f"- {case.governor_line}" in context
        assert f"- {case.cgroup_line}" in context

    @pytest.mark.django_db
    def test_a_swap_incident_carries_the_block_too(self, box: StagedBox) -> None:
        assert "Box memory at firing" in _ticket_context(_report("swap"))

    @pytest.mark.django_db
    def test_a_pressure_incident_without_a_cause_keeps_the_three_line_context(self, box: StagedBox) -> None:
        report = replace(_report("unnamed"), payload={"suggested_action": "Inspect unnamed."})

        assert _ticket_context(report) == (
            "Self-improvement finding: 176 pressure admissions in 30 min share cause unnamed (peak 2.65)\n"
            "Dedup key: pressure_incident::unnamed\n"
            "Suggested action: Inspect unnamed."
        )

    @pytest.mark.django_db
    def test_another_detector_naming_memory_keeps_the_three_line_context(self, box: StagedBox) -> None:
        assert "Box memory" not in _ticket_context(_report("memory", detector="telemetry_gap"))

    @pytest.mark.django_db
    def test_unreadable_reads_are_named_and_the_ticket_is_still_created(self, box: StagedBox) -> None:
        (box.cgroup / "memory.stat").unlink()
        (box.proc_root / str(ORPHAN_MATRIX.pid) / "cwd").unlink()
        (box.proc_root / str(ORPHAN_MATRIX.pid) / "cwd").mkdir()
        (box.proc_root / "7001").mkdir()
        (box.proc_root / "7001" / "stat").mkdir()

        context = _ticket_context(_report("memory"))

        assert "cgroup memory.stat: unreadable (FileNotFoundError)" in context
        assert "pid 5001 ppid 1 age 3h12m rss 610 MiB python unreadable (OSError) detached" in context
        assert "unreadable pids: 1 (IsADirectoryError)" in context

    @pytest.mark.django_db
    def test_an_unreadable_process_table_is_named_and_the_ram_scopes_still_render(self, box: StagedBox) -> None:
        (box.proc_root / "uptime").unlink()

        context = _ticket_context(_report("memory"))

        assert "process scan unreadable (FileNotFoundError)" in context
        assert "governor figure: 4710 MiB (binding scope: host)" in context

    @pytest.mark.django_db
    def test_a_memory_stat_with_no_known_key_says_so_instead_of_rendering_empty(self, box: StagedBox) -> None:
        (box.cgroup / "memory.stat").write_text("file_mapped 5\n", encoding="utf-8")

        assert "cgroup memory.stat (MiB): no recognised keys" in _ticket_context(_report("memory"))

    @pytest.mark.django_db
    def test_a_pid_that_vanishes_mid_scan_is_skipped(self, box: StagedBox) -> None:
        (box.proc_root / "7002").mkdir()

        context = _ticket_context(_report("memory"))

        assert "unreadable pids" not in context
        assert "processes: 6 with RSS" in context

    @pytest.mark.django_db
    def test_a_box_without_proc_says_the_scan_is_unavailable(self, box: StagedBox) -> None:
        with patch.object(box_pressure_evidence, "platform", SimpleNamespace(system=lambda: "Darwin")):
            context = _ticket_context(_report("memory"))

        assert "process scan unavailable on Darwin" in context
        assert "governor figure: 4710 MiB" in context

    @pytest.mark.django_db
    def test_a_re_fire_onto_an_unfinished_ticket_keeps_its_first_snapshot(self, box: StagedBox) -> None:
        first = run_action_ladder(_report("memory"))
        assert first is not None
        SelfImproveFiring.objects.filter(pk=first.firing.pk).update(resolved_at=timezone.now())
        snapshot = Ticket.objects.get(pk=first.firing.ticket_id).context
        box.add(Proc(8001, 1, "late", 777))

        second = run_action_ladder(_report("memory", state_hash="second"))

        assert second is not None
        assert second.firing.ticket_id == first.firing.ticket_id
        assert Ticket.objects.get(pk=second.firing.ticket_id).context == snapshot

    @pytest.mark.django_db(transaction=True)
    def test_the_snapshot_is_taken_before_the_firing_transaction_opens_and_its_row_is_written(
        self, box: StagedBox
    ) -> None:
        seen: list[tuple[bool, bool]] = []
        real = box_pressure_evidence.ticket_evidence

        def spy(report: DetectorReport) -> str:
            seen.append(
                (connection.in_atomic_block, SelfImproveFiring.objects.filter(dedup_key=report.dedup_key).exists())
            )
            return real(report)

        with patch.object(box_pressure_evidence, "ticket_evidence", spy):
            _ticket_context(_report("memory"))

        assert seen == [(False, False)]

    @pytest.mark.django_db
    def test_a_load_ticket_carries_the_box_load_at_firing(self, box: StagedBox) -> None:
        context = _ticket_context(_report("load"))

        assert context.startswith(
            "Self-improvement finding: 176 pressure admissions in 30 min share cause load (peak 2.65)\n"
            "Dedup key: pressure_incident::load\n"
            "Suggested action: Inspect load.\n"
            "Box load at firing (pressure_incident::load):\n"
        )
        assert _load_lines(context) == [
            f"- load average (1/5/15 min): 28.10 25.40 24.50; 27 runnable of 715 tasks; {HOST_CORES} host cores",
            "- cgroup cpu.max: 7.50 cores quota",
            "- cgroup cpu.stat (cumulative): nr_periods 12345, nr_throttled 678, throttled_usec 9012345",
        ]
        assert "Box memory at firing" not in context
        assert "governor figure" not in context

    @pytest.mark.django_db
    def test_the_load_processes_are_ranked_by_average_cpu_over_their_age_children_included(
        self, box: StagedBox
    ) -> None:
        context = _ticket_context(_report("load"))

        assert "- top 8 by average CPU over their age:" in context
        assert _ranked_pids(context) == [5001, 4003, 4001, WORKER_PID, 4002]
        assert f"  pid 5001 ppid 1 age 3h12m cpu 2.00 cores python t3-teatree/{OTHER_TICKET} detached" in context
        assert f"  pid 4003 ppid 4002 age 2m cpu 1.00 cores pytest t3-teatree/{THIS_TICKET} attached" in context
        assert (
            f"  pid 4001 ppid {WORKER_PID} age 1h00m cpu 0.50 cores claude t3-teatree/{THIS_TICKET} attached" in context
        )

    @pytest.mark.django_db
    def test_a_process_younger_than_a_minute_is_not_ranked_however_hot_it_runs(self, box: StagedBox) -> None:
        box.add(Proc(5004, 1, "hot", 5, age_s=59, cwd="/tmp/hot/run", cpu=Cpu(user_s=59 * 4)))

        context = _ticket_context(_report("load"))

        assert 5004 not in _ranked_pids(context)
        assert (
            "- processes aged 60s or more: 5, 3.60 cores summed lifetime averages, reaped children included; 1 detached, 2.00 cores"
            in context
        )

    @pytest.mark.django_db
    def test_the_detached_figure_is_the_sum_of_the_detached_processes(self, box: StagedBox) -> None:
        box.add(Proc(5003, 1, "python", 40, age_s=600, cwd=TICKET_DIR.format(OTHER_TICKET), cpu=Cpu(300)))

        context = _ticket_context(_report("load"))

        assert (
            "- processes aged 60s or more: 6, 4.10 cores summed lifetime averages, reaped children included; 2 detached, 2.50 cores"
            in context
        )

    @pytest.mark.django_db
    def test_the_load_ranking_is_bounded_to_eight_processes(self, box: StagedBox) -> None:
        for pid in range(6000, 6020):
            box.add(Proc(pid, 1, "filler", 1, age_s=600, cpu=Cpu(user_s=(pid - 5999) * 10)))

        context = _ticket_context(_report("load"))

        assert _ranked_pids(context) == [5001, 4003, 4001, 6019, 6018, 6017, 6016, 6015]
        assert "processes aged 60s or more: 25" in context

    @pytest.mark.django_db
    def test_no_command_line_environment_token_or_absolute_path_reaches_a_load_ticket(self, box: StagedBox) -> None:
        context = _ticket_context(_report("load"))

        assert "pid 5001 ppid 1" in context
        assert TOKEN not in context
        assert "/home/factory" not in context
        assert "/t160_matrix/run3" not in context

    @pytest.mark.django_db
    def test_unreadable_load_reads_are_named_and_the_ticket_is_still_created(self, box: StagedBox) -> None:
        (box.proc_root / "loadavg").unlink()
        (box.cgroup / "cpu.max").unlink()
        (box.cgroup / "cpu.stat").unlink()

        context = _ticket_context(_report("load"))

        assert _load_lines(context) == [
            "- load average (1/5/15 min): unreadable (FileNotFoundError)",
            "- cgroup cpu.max: unreadable (FileNotFoundError)",
            "- cgroup cpu.stat (cumulative): unreadable (FileNotFoundError)",
        ]
        assert "- top 8 by average CPU over their age:" in context

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("max_line", "quota"),
        [
            pytest.param("max 100000", "no quota", id="uncapped"),
            pytest.param("300000 200000", "1.50 cores quota", id="period-not-100ms"),
            pytest.param("750000", "unreadable (ValueError)", id="malformed"),
        ],
    )
    def test_an_uncapped_or_malformed_cpu_quota_is_named_instead_of_rendered_in_cores(
        self, box: StagedBox, max_line: str, quota: str
    ) -> None:
        box.stage_cpu(max_line=max_line, stat=LOADED_CPU_STAT)

        assert f"- cgroup cpu.max: {quota}" in _ticket_context(_report("load"))

    @pytest.mark.django_db
    def test_a_cpu_stat_without_throttling_counters_says_so_instead_of_rendering_empty(self, box: StagedBox) -> None:
        box.stage_cpu(max_line="max 100000", stat="usage_usec 123\nuser_usec 100\n")

        assert "- cgroup cpu.stat (cumulative): no recognised keys" in _ticket_context(_report("load"))

    @pytest.mark.django_db
    def test_an_unreadable_process_table_is_named_and_the_load_scopes_still_render(self, box: StagedBox) -> None:
        (box.proc_root / "uptime").unlink()

        context = _ticket_context(_report("load"))

        assert "process scan unreadable (FileNotFoundError)" in context
        assert "- cgroup cpu.max: 7.50 cores quota" in context

    @pytest.mark.django_db
    def test_a_load_ticket_names_an_unreadable_worker_pid_and_unreadable_processes(self, box: StagedBox) -> None:
        default_pid_path(WORKER_SINGLETON).unlink()
        (box.proc_root / "7001").mkdir()
        (box.proc_root / "7001" / "stat").mkdir()

        context = _ticket_context(_report("load"))

        assert "worker pid unreadable: only the claude CLI counts as attached" in context
        assert "unreadable pids: 1 (IsADirectoryError)" in context
        assert f"  pid {WORKER_PID} ppid 1 age 2h46m cpu 0.10 cores t3 - detached" in context
