import os
import platform
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from teatree.loop.self_improve.detectors.base import DetectorReport
from teatree.utils import ram_probe, ram_scope
from teatree.utils.singleton import WORKER_SINGLETON, default_pid_path, read_pid

PROC_ROOT = Path("/proc")
RAM_CAUSES = frozenset({"memory", "swap"})
LOAD_CAUSES = frozenset({"load"})
AGENT_CLIS = frozenset({"claude"})
TOP_PROCESSES = 8
MIN_CPU_AGE_S = 60
STAT_KEYS = ("anon", "shmem", "active_file", "inactive_file", "slab_reclaimable")
CPU_STAT_KEYS = ("nr_periods", "nr_throttled", "throttled_usec")
VANISHED = (FileNotFoundError, ProcessLookupError)
_MIB = 1024 * 1024
_SECONDS_PER_MINUTE = 60
_MINUTES_PER_HOUR = 60
_UNSAFE = re.compile(r"[^\w.+-]")
_WORKSPACE_DIR = re.compile(r"/t3-workspaces/([^/]+)/([^/]+)")
_TMP_DIR = re.compile(r"^/tmp/([^/]+)")


def _age(seconds: int) -> str:
    minutes, rest = divmod(seconds, _SECONDS_PER_MINUTE)
    if not minutes:
        return f"{rest}s"
    hours, minutes = divmod(minutes, _MINUTES_PER_HOUR)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def _safe(text: str) -> str:
    return _UNSAFE.sub("?", text)[:80]


def _mib(value: int | None) -> str:
    return "unreadable" if value is None else f"{value} MiB"


def _soft(read: Callable[[], str]) -> str:
    try:
        return read()
    except (OSError, ValueError) as error:
        return f"unreadable ({type(error).__name__})"


@dataclass(frozen=True, slots=True)
class RamScopes:
    governor_mib: int | None
    host_mib: int | None
    cgroup_limit_mib: int | None
    cgroup_headroom_below_host_mib: int | None
    box_scoped: bool

    @classmethod
    def read(cls) -> Self:
        snapshot = ram_scope.read_ram_headroom()
        host, available = snapshot.host_available_mib, snapshot.available_mib
        cgroup_is_lower = available is not None and (host is None or available < host)
        return cls(
            governor_mib=snapshot.box_watermark_mib,
            host_mib=host,
            cgroup_limit_mib=snapshot.cgroup_limit_mib,
            cgroup_headroom_below_host_mib=available if cgroup_is_lower else None,
            box_scoped=snapshot.cgroup_is_box_scoped,
        )

    @property
    def cgroup_binds(self) -> bool:
        return self.box_scoped and self.cgroup_headroom_below_host_mib is not None

    def _headroom(self) -> str:
        if self.cgroup_headroom_below_host_mib is None and self.host_mib is not None:
            return f"not below host {self.host_mib} MiB, or unreadable"
        return _mib(self.cgroup_headroom_below_host_mib)

    def render(self) -> list[str]:
        scope = "cgroup" if self.cgroup_binds else "host"
        if self.cgroup_limit_mib is None:
            cgroup = "no cap read"
        else:
            kind = "box-scoped" if self.box_scoped else "not box-scoped"
            cgroup = f"cap {self.cgroup_limit_mib} MiB, {kind}, headroom {self._headroom()}"
        return [
            f"- governor figure: {_mib(self.governor_mib)} (binding scope: {scope})",
            f"- host MemAvailable: {_mib(self.host_mib)}",
            f"- cgroup: {cgroup}",
        ]


def _cgroup_split_line() -> str:
    try:
        raw = ram_probe.cgroup_file("memory.stat").read_text(encoding="utf-8")
    except OSError as error:
        return f"- cgroup memory.stat: unreadable ({type(error).__name__})"
    pairs = (line.partition(" ") for line in raw.splitlines())
    stat = {key: int(value) for key, _, value in pairs if key in STAT_KEYS and value.strip().isdigit()}
    split = ", ".join(f"{key} {stat[key] // _MIB}" for key in STAT_KEYS if key in stat)
    return f"- cgroup memory.stat (MiB): {split or 'no recognised keys'}"


@dataclass(frozen=True, slots=True)
class LoadScope:
    loadavg: str
    quota: str
    throttling: str

    @classmethod
    def read(cls) -> Self:
        return cls(loadavg=_soft(cls._loadavg), quota=_soft(cls._quota), throttling=_soft(cls._throttling))

    @staticmethod
    def _loadavg() -> str:
        one, five, fifteen, tasks = (PROC_ROOT / "loadavg").read_text(encoding="utf-8").split()[:4]
        runnable, _, total = tasks.partition("/")
        return f"{one} {five} {fifteen}; {runnable} runnable of {total} tasks; {os.cpu_count()} host cores"

    @staticmethod
    def _quota() -> str:
        quota, period = ram_probe.cgroup_file("cpu.max").read_text(encoding="utf-8").split()
        return "no quota" if quota == "max" else f"{int(quota) / int(period):.2f} cores quota"

    @staticmethod
    def _throttling() -> str:
        raw = ram_probe.cgroup_file("cpu.stat").read_text(encoding="utf-8")
        stat = dict(line.split() for line in raw.splitlines())
        return ", ".join(f"{key} {stat[key]}" for key in CPU_STAT_KEYS if key in stat) or "no recognised keys"

    def render(self) -> list[str]:
        return [
            f"- load average (1/5/15 min): {self.loadavg}",
            f"- cgroup cpu.max: {self.quota}",
            f"- cgroup cpu.stat (cumulative): {self.throttling}",
        ]


@dataclass(frozen=True, slots=True)
class ProcessRow:
    pid: int
    ppid: int
    age_s: int
    rss_bytes: int
    cpu_s: float
    comm: str
    slug: str
    attached: bool

    @property
    def avg_cores(self) -> float:
        return self.cpu_s / self.age_s

    def _describe(self, figure: str) -> str:
        state = "attached" if self.attached else "detached"
        identity = f"pid {self.pid} ppid {self.ppid} age {_age(self.age_s)}"
        return f"{identity} {figure} {self.comm} {self.slug} {state}"

    def render(self) -> str:
        return self._describe(f"rss {self.rss_bytes // _MIB} MiB")

    def render_cpu(self) -> str:
        return self._describe(f"cpu {self.avg_cores:.2f} cores")


@dataclass(frozen=True, slots=True)
class ProcessScan:
    rows: tuple[ProcessRow, ...]
    unreadable: tuple[tuple[str, int], ...]
    worker_known: bool

    @classmethod
    def read(cls, root: Path) -> Self:
        worker_pid = read_pid(default_pid_path(WORKER_SINGLETON))
        uptime = float((root / "uptime").read_text(encoding="utf-8").split()[0])
        page_bytes, clock_ticks = os.sysconf("SC_PAGE_SIZE"), os.sysconf("SC_CLK_TCK")
        parents: dict[int, tuple[int, str]] = {}
        measured: list[tuple[int, int, int, int, float]] = []
        unreadable: Counter[str] = Counter()
        for entry in root.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                comm, ppid, start_ticks, rss_pages, cpu_ticks = cls._parse_stat(
                    (entry / "stat").read_text(errors="replace")
                )
            except VANISHED:
                continue
            except (OSError, ValueError, IndexError) as error:
                unreadable[type(error).__name__] += 1
                continue
            pid = int(entry.name)
            parents[pid] = (ppid, comm)
            if rss_pages:
                age_s = max(0, int(uptime - start_ticks / clock_ticks))
                measured.append((pid, age_s, rss_pages * page_bytes, ppid, cpu_ticks / clock_ticks))
        rows = tuple(
            ProcessRow(
                pid=pid,
                ppid=ppid,
                age_s=age_s,
                rss_bytes=rss_bytes,
                cpu_s=cpu_s,
                comm=_safe(parents[pid][1]),
                slug=cls._slug(root / str(pid)),
                attached=cls._attached(pid, parents, worker_pid),
            )
            for pid, age_s, rss_bytes, ppid, cpu_s in measured
        )
        return cls(rows=rows, unreadable=tuple(sorted(unreadable.items())), worker_known=worker_pid is not None)

    @staticmethod
    def _parse_stat(raw: str) -> tuple[str, int, int, int, int]:
        fields = raw[raw.rindex(")") + 1 :].split()
        cpu_ticks = sum(int(ticks) for ticks in fields[11:15])
        return raw[raw.index("(") + 1 : raw.rindex(")")], int(fields[1]), int(fields[19]), int(fields[21]), cpu_ticks

    @staticmethod
    def _attached(pid: int, parents: dict[int, tuple[int, str]], worker_pid: int | None) -> bool:
        seen: set[int] = set()
        while pid not in seen:
            seen.add(pid)
            if pid == worker_pid:
                return True
            if pid not in parents:
                return False
            ppid, comm = parents[pid]
            if comm in AGENT_CLIS:
                return True
            pid = ppid
        return False

    @staticmethod
    def _slug(process_dir: Path) -> str:
        try:
            cwd = str((process_dir / "cwd").readlink()).removesuffix(" (deleted)")
        except OSError as error:
            return f"unreadable ({type(error).__name__})"
        if workspace := _WORKSPACE_DIR.search(cwd):
            return "/".join(_safe(part) for part in workspace.groups())
        if scratch := _TMP_DIR.match(cwd):
            return f"tmp/{_safe(scratch[1])}"
        return "-"

    def _notes(self) -> list[str]:
        worker = [] if self.worker_known else ["- worker pid unreadable: only the claude CLI counts as attached"]
        return [*worker, *(f"- unreadable pids: {count} ({error_class})" for error_class, count in self.unreadable)]

    def render(self) -> list[str]:
        detached = [row for row in self.rows if not row.attached]
        total = sum(row.rss_bytes for row in self.rows) // _MIB
        detached_mib = sum(row.rss_bytes for row in detached) // _MIB
        summary = (
            f"- processes: {len(self.rows)} with RSS, {total} MiB total; {len(detached)} detached, {detached_mib} MiB"
        )
        ranked = sorted(self.rows, key=lambda row: (-row.rss_bytes, row.pid))
        return [
            summary,
            *self._notes(),
            f"- top {TOP_PROCESSES} by RSS:",
            *(f"  {row.render()}" for row in ranked[:TOP_PROCESSES]),
        ]

    def render_cpu(self) -> list[str]:
        aged = [row for row in self.rows if row.age_s >= MIN_CPU_AGE_S]
        detached = [row for row in aged if not row.attached]
        summary = (
            f"- processes aged {MIN_CPU_AGE_S}s or more: {len(aged)}, "
            f"{sum(row.avg_cores for row in aged):.2f} cores summed lifetime averages, reaped children included; "
            f"{len(detached)} detached, {sum(row.avg_cores for row in detached):.2f} cores"
        )
        ranked = sorted(aged, key=lambda row: (-row.avg_cores, row.pid))
        return [
            summary,
            *self._notes(),
            f"- top {TOP_PROCESSES} by average CPU over their age:",
            *(f"  {row.render_cpu()}" for row in ranked[:TOP_PROCESSES]),
        ]


def _process_lines(render: Callable[[ProcessScan], list[str]]) -> list[str]:
    if (system := platform.system()) != "Linux":
        return [f"- process scan unavailable on {system}"]
    try:
        return render(ProcessScan.read(PROC_ROOT))
    except (OSError, ValueError, IndexError) as error:
        return [f"- process scan unreadable ({type(error).__name__})"]


def ticket_evidence(report: DetectorReport) -> str:
    if report.detector != "pressure_incident":
        return ""
    cause = report.payload.get("cause")
    if cause in RAM_CAUSES:
        title = "Box memory"
        lines = [*RamScopes.read().render(), _cgroup_split_line(), *_process_lines(ProcessScan.render)]
    elif cause in LOAD_CAUSES:
        title = "Box load"
        lines = [*LoadScope.read().render(), *_process_lines(ProcessScan.render_cpu)]
    else:
        return ""
    return "\n".join([f"{title} at firing ({report.dedup_key}):", *lines])
