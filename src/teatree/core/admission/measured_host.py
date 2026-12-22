import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path

from teatree.core.admission.measured_admission import DATA_DISK, WORKSPACE_DISK, Metric, Sample
from teatree.core.admission.runtime_hooks import hooks
from teatree.utils.ram_probe import linux_meminfo
from teatree.utils.ram_scope import MEMORY_EVENTS, cgroup_v2_reclaimable_bytes, read_cgroup_memory_events

PERCENT = 100
GIB = 1024**3
#: Names the directory of the cgroup the worker shares with the agent slots, as the worker can read it.
POOL_CGROUP_SETTING = "FACTORY_POOL_CGROUP"
#: Where the sampler reads the host's process table, when a container mounts the host's one elsewhere.
HOST_PROC_SETTING = "FACTORY_HOST_PROC"
#: Where the sampler reads the cgroup tree, when a container mounts the host's one elsewhere.
CGROUP_ROOT_SETTING = "FACTORY_CGROUP_ROOT"


@contextmanager
def _observe(metrics: dict[str, Metric], now: float, source: Path) -> Generator[None]:
    try:
        yield
    except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError, StopIteration) as error:
        origin = error.filename if isinstance(error, OSError) and error.filename else source
        metrics.setdefault("read-error", Metric(float("nan"), str(origin), now, ""))


@dataclass(frozen=True)
class LinuxSampler:
    proc: Path = Path("/proc")
    cgroup: Path = Path("/sys/fs/cgroup")
    workspace: Path | None = None
    data: Path | None = None
    previous_swap: tuple[int, int, float] | None = None
    #: The cgroup that holds this process and every agent slot, where the deploy declares one: its memory is judged.
    pool: Path | None = None
    #: Each agent run is a pod of its own, so this process's memory limit says nothing about room for one more.
    runs_in_pods: bool = False

    def read(self, now: float, previous: tuple[int, int] | None) -> tuple[Sample, tuple[int, int] | None]:
        """Keep independent readings for diagnosis. Any failed source invalidates the sample."""
        metrics: dict[str, Metric] = {}
        boot = ""
        boot_id = self.proc / "sys/kernel/random/boot_id"
        with _observe(metrics, now, boot_id):
            boot = boot_id.read_text().strip()
        scope = f"host:{boot}" if boot else ""
        for resource in ("cpu", "io", "memory"):
            pressure = self.proc / "pressure" / resource
            with _observe(metrics, now, pressure):
                self._pressure(metrics, pressure, resource, now, scope)
        stat = self.proc / "stat"
        ticks = None
        with _observe(metrics, now, stat):
            rows = stat.read_text().splitlines()
            values = [int(value) for value in rows[0].split()[1:9]]
            ticks = (sum(values), values[3] + values[4])
            metrics["cores"] = Metric(
                sum(row.startswith("cpu") and row[3:4].isdigit() for row in rows), str(stat), now, scope
            )
            if previous is not None and ticks[0] > previous[0] and ticks[1] >= previous[1]:
                metrics["cpu.busy"] = Metric(
                    1 - (ticks[1] - previous[1]) / (ticks[0] - previous[0]), str(stat), now, scope
                )
        meminfo = self.proc / "meminfo"
        memory = linux_meminfo(meminfo)
        for key, name in (("MemTotal", "total"), ("MemAvailable", "available")):
            with _observe(metrics, now, meminfo):
                metrics[f"memory.{name}"] = Metric(memory[key] * 1024 / GIB, str(meminfo), now, scope)
        loadavg = self.proc / "loadavg"
        with _observe(metrics, now, loadavg):
            metrics["load"] = Metric(float(loadavg.read_text().split()[0]), str(loadavg), now, scope)
        if boot:
            with _observe(metrics, now, self.proc / "self/cgroup"):
                self._group(metrics, now, boot)
        with _observe(metrics, now, self.proc / "vmstat"):
            self._swap(metrics, now, scope)
        self._disk(metrics, now)
        return Sample(now, metrics), ticks

    def _swap(self, metrics: dict[str, Metric], now: float, scope: str) -> None:
        path = self.proc / "vmstat"
        counters = dict(row.split() for row in path.read_text().splitlines() if row.startswith(("pswpin ", "pswpout ")))
        incoming, outgoing = int(counters["pswpin"]), int(counters["pswpout"])
        for name, value in (("in", incoming), ("out", outgoing)):
            metrics[f"swap.{name}.total"] = Metric(value, str(path), now, scope)
        if self.previous_swap is not None:
            before_in, before_out, at = self.previous_swap
            if now > at and incoming >= before_in and outgoing >= before_out:
                metrics["swap.in"] = Metric((incoming - before_in) / (now - at), str(path), now, scope)
                metrics["swap.out"] = Metric((outgoing - before_out) / (now - at), str(path), now, scope)

    def _disk(self, metrics: dict[str, Metric], now: float) -> None:
        for prefix, root in ((WORKSPACE_DISK, self.workspace), (DATA_DISK, self.data)):
            if root is not None:
                self._volume(metrics, now, prefix, root)

    @staticmethod
    def _volume(metrics: dict[str, Metric], now: float, prefix: str, root: Path) -> None:
        path = root.resolve()
        while not path.exists() and path != path.parent:
            path = path.parent
        try:
            volume = os.statvfs(path)
            scope = f"volume:{path.stat().st_dev}"
            source = f"os.statvfs({path})"
            block = volume.f_frsize
            values = {
                "total": volume.f_blocks * block,
                "available": volume.f_bavail * block,
                "block": block,
            }
            if volume.f_files:
                values.update(
                    {
                        "inodes.total": volume.f_files,
                        "inodes.available": volume.f_favail,
                    }
                )
            metrics.update({prefix + name: Metric(value, source, now, scope) for name, value in values.items()})
        except OSError:
            # Missing required disk metrics close admission; never substitute /.
            return

    @staticmethod
    def _pressure(metrics: dict[str, Metric], path: Path, name: str, now: float, scope: str) -> None:
        rows = {
            parts[0]: dict(part.split("=", 1) for part in parts[1:])
            for row in path.read_text(encoding="utf-8").splitlines()
            if (parts := row.split())
        }
        for kind in ("some", "full"):
            # avg10 is the reading; the kernel's avg60 and avg300 carry its trend (rising when 10 > 60 > 300).
            # All three averages are required: without avg60/avg300 a rising trend would read as calm.
            for span, suffix in (("avg10", ""), ("avg60", ".avg60"), ("avg300", ".avg300")):
                value = float(rows[kind][span])
                if not 0 <= value <= PERCENT:
                    raise ValueError(value)
                metrics[f"{name}.{kind}{suffix}"] = Metric(value, str(path), now, scope)

    @staticmethod
    def _binding(chain: list[Path], name: str) -> Path:
        """The cgroup, from this process's own up to the mount root, whose *name* limit binds tightest.

        CPU: the fewest cores (quota / period). Memory: the least free memory (limit - current, less the
        reclaimable cache). An unlimited cgroup never binds; with no limit anywhere the own cgroup is returned.
        """

        def headroom(group: Path) -> float | None:
            limit = group / name
            if not limit.exists():
                return None
            fields = limit.read_text().split()
            if fields[0] == "max":
                return None
            if name == "cpu.max":
                return float(fields[0]) / float(fields[1])
            return int(fields[0]) - LinuxSampler._memory_used(group)

        limited = [(value, group) for group in chain if (value := headroom(group)) is not None]
        return min(limited, key=itemgetter(0))[1] if limited else chain[0]

    @staticmethod
    def _memory_used(group: Path) -> int:
        """``memory.current`` less the page cache and slab the kernel reclaims on demand, as ``MemAvailable`` does."""
        used = int((group / "memory.current").read_text())
        if used < 0:
            raise ValueError(used)
        return max(0, used - cgroup_v2_reclaimable_bytes(group / "memory.stat"))

    def _group(self, metrics: dict[str, Metric], now: float, boot: str) -> None:
        row = next(line for line in (self.proc / "self/cgroup").read_text().splitlines() if line.startswith("0::"))
        scope = f"cgroup:{boot}:{row[3:]}"
        # This process's own cgroup when the mount shows it below the root; the mount root itself when the
        # container's cgroup namespace makes its cgroup the root ("0::/").
        child = self.cgroup / row[3:].lstrip("/")
        own = child if (child / "cpu.max").exists() else self.cgroup
        chain = [own, *[parent for parent in own.parents if parent.is_relative_to(self.cgroup)]]
        with _observe(metrics, now, own / "cpu.max"):
            root = self._binding(chain, "cpu.max")
            quota, period = (root / "cpu.max").read_text().split()
            if quota != "max":
                cores = float(quota) / float(period)
                if cores <= 0:
                    raise ValueError(cores)
                metrics["cgroup.cpu.limit"] = Metric(cores, str(root / "cpu.max"), now, scope)
                self._pressure(metrics, root / "cpu.pressure", "cgroup.cpu", now, scope)
        io_pressure = own / "io.pressure"
        if io_pressure.exists():
            with _observe(metrics, now, io_pressure):
                self._pressure(metrics, io_pressure, "cgroup.io", now, scope)
        if self.pool is None:
            self._memory(metrics, self._binding(chain, "memory.max"), now, scope)
            return
        try:
            self._memory(metrics, self.pool, now, scope)
        except (OSError, ValueError, KeyError, IndexError):
            # Admission closes to one seat on the raise; this alert says why.
            if hooks.unmeasured is not None:
                hooks.unmeasured(f"pool cgroup {self.pool}")
            raise

    def _memory(self, metrics: dict[str, Metric], root: Path, now: float, scope: str) -> None:
        maximum = (root / "memory.max").read_text().strip()
        if maximum == "max" and self.pool is not None:
            raise ValueError(maximum)
        if maximum != "max":
            if self.pool is not None or not self.runs_in_pods:
                total = int(maximum) / GIB
                used = self._memory_used(root) / GIB
                if total <= 0:
                    raise ValueError(total)
                metrics["cgroup.memory.total"] = Metric(total, str(root / "memory.max"), now, scope)
                metrics["cgroup.memory.available"] = Metric(
                    max(0, total - used), str(root / "memory.current"), now, scope
                )
            self._pressure(metrics, root / "memory.pressure", "cgroup.memory", now, scope)
            self._memory_events(metrics, root / MEMORY_EVENTS, now, scope)

    def _memory_events(self, metrics: dict[str, Metric], path: Path, now: float, scope: str) -> None:
        # Counted over the whole subtree, so a kill in a slot shows in the pool. A declared pool must carry the file.
        if self.pool is None and not path.exists():
            return
        counts = read_cgroup_memory_events(path)
        for name in ("oom", "oom_kill"):
            metrics[f"cgroup.memory.{name}"] = Metric(counts[name], str(path), now, scope)
