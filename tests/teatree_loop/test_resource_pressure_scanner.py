"""Tests for :class:`ResourcePressureScanner` — disk/RAM auto-free scanner.

The scanner measures *absolute* free disk (``os.statvfs``) and reclaimable
RAM (``/proc/meminfo``) every cadence window,
classifies a pressure level, and emits ``resource.*`` signals. The freeing
itself is the mechanical handler's job (tested in
``test_resource_pressure_mechanical``); these tests pin the measurement
parsing, the RAM reader and its INERT signal,
the absolute-bytes classification, the
cadence + freeing-rate-limit gates, and the consecutive-CRITICAL counter.

Only the unstoppable externals are mocked: ``os.statvfs`` (a real fill-up
can't be staged on the CI disk) and the clock via marker timestamps. The reader is
exercised against a REAL ``/proc/meminfo``-shaped file on disk. The marker,
signals, and classification run against the real Django ORM + real scanner.
"""

import datetime as _dt
import errno
import inspect
import os
from contextlib import AbstractContextManager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.cleanup.reclaim_pressure import DISK_FREE_TARGET_GB
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.loop.dispatch import dispatch
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.resource_pressure import (
    ResourcePressureScanner,
    _disk_probe_paths,
    measure_resources,
    read_disk_free_gb,
    read_disk_reserved_gb,
    read_ram_avail_gb,
)

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_GIB = 1024 * 1024 * 1024
_MODULE = "teatree.loop.scanners.resource_pressure"
_RAM_PROBE = "teatree.utils.ram_probe"
_RAM_SCOPE = "teatree.utils.ram_scope"

# A real ``/proc/meminfo`` head from a 30 GiB Linux box under the pressure that
# OOM-killed the worker three times: 1 GiB MemAvailable, below the 1.5 GB
# CRITICAL threshold. MemFree is deliberately far lower than MemAvailable — the
# kernel's MemAvailable already credits reclaimable page cache, which is exactly
# why it, not MemFree, is the honest figure.
_MEMINFO_CRITICAL = """MemTotal:       31457280 kB
MemFree:          204800 kB
MemAvailable:    1048576 kB
Buffers:           81920 kB
Cached:          1130496 kB
SwapTotal:             0 kB
"""

# The same box with room to breathe: 20 GiB MemAvailable.
_MEMINFO_HEALTHY = """MemTotal:       31457280 kB
MemFree:        18874368 kB
MemAvailable:   20971520 kB
Buffers:          409600 kB
Cached:          2097152 kB
"""


@pytest.fixture(autouse=True)
def _isolate_the_free_space_target_band(monkeypatch: pytest.MonkeyPatch) -> None:
    """The free-space target band has its own tests; the others pin the warn and critical bands alone."""
    monkeypatch.setattr(f"{_MODULE}.DISK_FREE_TARGET_GB", 0.0)


class DiskMeasurementTests(TestCase):
    """Disk free is absolute bytes from ``statvfs`` — never a percent of total."""

    def test_reads_absolute_free_bytes_not_percent(self) -> None:
        # APFS trap: 460 G nominal total, 7 G free. f_bavail*f_frsize = the 7 G,
        # which is what matters — a percent-of-total would read "98 % free = fine".
        class _Stat:
            f_bavail = 7 * _GIB // 4096
            f_frsize = 4096

        with patch("teatree.loop.scanners.resource_pressure.os.statvfs", return_value=_Stat()):
            free_gb = read_disk_free_gb("/")
        assert free_gb == pytest.approx(7.0, abs=0.01)

    def test_statvfs_oserror_returns_none(self) -> None:
        with patch("teatree.loop.scanners.resource_pressure.os.statvfs", side_effect=OSError):
            assert read_disk_free_gb("/") is None

    def test_reserved_blocks_are_free_to_root_but_unavailable_to_the_worker(self) -> None:
        class _Stat:
            f_bfree = 16 * _GIB // 4096
            f_bavail = 7 * _GIB // 4096
            f_frsize = 4096

        with patch(f"{_MODULE}.os.statvfs", return_value=_Stat()):
            assert read_disk_reserved_gb("/") == pytest.approx(9.0)


class CgroupProbeVisibilityTests(TestCase):
    def test_lost_cgroup_guard_is_reported_even_when_host_ram_is_healthy(self) -> None:
        with (
            _stub_disk(100.0),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=20.0),
            patch(f"{_MODULE}.cgroup_memory_probe_inert", return_value=True),
        ):
            signals = ResourcePressureScanner().scan()
        assert len(signals) == 1
        assert signals[0].kind == "resource.probe_inert"
        assert signals[0].payload["resource"] == "cgroup"


class DiskProbePathTests(TestCase):
    """The ladder must measure the volume the checkout pool fills, not the container rootfs.

    #4244: from inside the worker container
    ``statvfs("/")`` reports the Docker VM's own ext4 disk, not the
    host volume the worktree root is bind-mounted from. Probing ``/``
    therefore classified a full host as healthy and the whole disk ladder — every
    lever on it, not just eviction — was dead at any host fullness.
    """

    def test_measure_probes_the_worktree_root(self) -> None:
        root = Path("/some/worktree/root")
        with (
            patch(f"{_MODULE}.worktree_root", return_value=root),
            _stub_disk(42.3) as read,
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
        ):
            reading = measure_resources()
        assert read.call_args.args == (str(root),)
        assert reading.disk_free_gb == pytest.approx(42.3)

    def test_an_unresolvable_worktree_root_falls_back_to_the_filesystem_root(self) -> None:
        """A pre-Django or misconfigured venue must still get a reading, never an exception."""
        with (
            patch(f"{_MODULE}.worktree_root", side_effect=RuntimeError("no overlay")),
            _stub_disk(100.0) as read,
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
        ):
            reading = measure_resources()
        assert read.call_args.args == ("/",)
        assert reading.disk_free_gb == pytest.approx(100.0)
        assert not reading.disk_probe_degraded, "a venue that never named a volume is not measuring the wrong one"

    def test_a_resolved_but_absent_worktree_root_falls_back_to_its_nearest_existing_ancestor(self) -> None:
        """The half that actually happens: the resolver SUCCEEDS and names a path nothing created.

        ``worktree_root()`` is a pure resolver that never touches the filesystem
        (``config/loader.py``), with directory creation deferred to the point of use — so it
        routinely returns a path that does not exist. Falling straight to ``/`` re-acquires
        the founding bug on that path: inside the worker container ``/`` is the Docker VM's
        own disk. The ancestors are on the volume that was meant, in both venues.
        """
        absent = Path.home() / "nonexistent-teatree-probe-4244" / "deeper"
        with (
            patch(f"{_MODULE}.worktree_root", return_value=absent),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
        ):
            reading = measure_resources()
        assert reading.disk_answered_by == str(Path.home()), (
            f"the probe skipped past the volume that was meant: {reading.disk_probed_paths}"
        )
        assert not reading.disk_probe_inert
        assert not reading.disk_probe_degraded, "an ancestor on the right volume answered, so nothing is degraded"

    def test_a_reading_that_had_to_come_from_the_filesystem_root_is_marked_degraded(self) -> None:
        """A real number about the WRONG volume is confidently wrong — the ladder must say so.

        This is the founding bug's shape: 384.0 GB from the container rootfs while the host
        volume holding the checkouts had 42.3. It is used (better than none) and reported.
        """

        # `/` answers a pinned 100 GB: its real free space is the runner's, and the build floor beats any threshold.
        def root_only(path: str) -> os.statvfs_result:
            if path != "/":
                raise FileNotFoundError(path)
            return _disk_stat(100)

        with (
            patch(f"{_MODULE}.worktree_root", return_value=Path("/nonexistent-teatree-probe-4244")),
            patch(f"{_MODULE}.os.statvfs", side_effect=root_only),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
        ):
            signals = ResourcePressureScanner().scan()
            reading = measure_resources()

        assert reading.disk_probe_degraded, reading
        assert reading.disk_answered_by == "/"
        assert [s.kind for s in signals] == ["resource.probe_degraded"], [s.kind for s in signals]
        assert signals[0].payload["resource"] == "disk"
        assert "/nonexistent-teatree-probe-4244" in signals[0].payload["reason"]

    def test_the_inert_signal_names_the_paths_that_were_actually_probed(self) -> None:
        """Re-deriving the ladder logs a second exception and can name a different set."""
        with (
            patch(f"{_MODULE}.worktree_root", return_value=Path("/nonexistent-teatree-probe-4244")),
            patch(f"{_MODULE}.os.statvfs", side_effect=OSError),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
            patch(f"{_MODULE}._disk_probe_paths", wraps=_disk_probe_paths) as ladder,
        ):
            signals = ResourcePressureScanner().scan()

        assert ladder.call_count == 1, "the signal re-derived the ladder instead of reading the reading"
        assert "/nonexistent-teatree-probe-4244" in signals[0].payload["reason"]

    def test_a_disk_probe_no_path_can_answer_is_reported_inert(self) -> None:
        """Unlike RAM, the disk half had no inert signal at all — it failed open and SILENTLY."""
        with (
            patch(f"{_MODULE}.worktree_root", return_value=Path("/nonexistent-teatree-probe-4244")),
            patch(f"{_MODULE}.os.statvfs", side_effect=OSError),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=8.0),
        ):
            signals = ResourcePressureScanner().scan()
        assert [s.kind for s in signals] == ["resource.probe_inert"]
        assert signals[0].payload["resource"] == "disk"
        assert "/nonexistent-teatree-probe-4244" in signals[0].payload["reason"]

    def test_the_probe_path_is_required_so_the_next_caller_cannot_re_acquire_the_bug(self) -> None:
        """A ``"/"`` default is the bug in one keystroke — the docstring says so; the signature must too.

        Asserted on the signature rather than by calling it wrongly: ``ty`` rightly refuses
        a no-argument call at check time, so that shape would only be reachable behind a
        suppression — and the claim here is about the DEFAULT, which is what a signature says.
        """
        default = inspect.signature(read_disk_free_gb).parameters["path"].default
        assert default is inspect.Parameter.empty, (
            f"a default probe path ({default!r}) lets the next caller silently re-acquire the container-rootfs read"
        )


def _disk_stat(free_gb: float, *, reserved_gb: float = 0, inodes_free_percent: float | None = 80) -> os.statvfs_result:
    block_size = 4096
    available = round(free_gb * _GIB / block_size)
    reserved = round(reserved_gb * _GIB / block_size)
    total_inodes = 10_000 if inodes_free_percent is not None else 0
    free_inodes = round((inodes_free_percent or 0) * 100)
    return os.statvfs_result(
        (
            block_size,
            block_size,
            200 * _GIB // block_size,
            available + reserved,
            available,
            total_inodes,
            free_inodes,
            free_inodes,
            0,
            255,
        )
    )


def _stub_disk(
    free_gb: float | None, *, reserved_gb: float = 0, inodes_free_percent: float | None = 80
) -> AbstractContextManager[MagicMock]:
    if free_gb is None:
        return patch(f"{_MODULE}.os.statvfs", side_effect=OSError)
    return patch(
        f"{_MODULE}.os.statvfs",
        return_value=_disk_stat(free_gb, reserved_gb=reserved_gb, inodes_free_percent=inodes_free_percent),
    )


class TestDiskReachNotice:
    @pytest.mark.parametrize("error_number", [errno.EACCES, errno.EIO, None])
    def test_scanner_reports_one_finding_for_an_unreadable_volume_until_it_recovers(
        self, tmp_path: Path, error_number: int | None
    ) -> None:
        root = tmp_path / "checkout"
        root.mkdir()
        fingerprint = f"disk_unmeasured:{root}"
        healthy = _disk_stat(100)

        def unreadable(path: str) -> os.statvfs_result:
            if error_number is None or path == str(root):
                raise OSError(error_number or errno.EIO, "cannot read volume")
            return healthy

        scanner = ResourcePressureScanner(cadence_minutes=0)
        with (
            patch(f"{_MODULE}.worktree_root", return_value=root),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=20.0),
            patch(f"{_MODULE}.cgroup_memory_probe_inert", return_value=False),
            patch.object(os, "statvfs", side_effect=unreadable) as read,
        ):
            [signal] = scanner.scan()
            notice = KnownIssue.objects.open().get(fingerprint=fingerprint)
            assert signal.kind == "resource.probe_inert"
            assert signal.payload["fingerprint"] == notice.fingerprint
            assert signal.summary == notice.summary.removesuffix(" (1 today)")
            assert dispatch([signal])[0].zone == "action_needed"
            read.assert_called_once_with(str(root))

            read.side_effect = None
            read.return_value = healthy
            assert scanner.scan() == []
        notice.refresh_from_db()
        assert notice.resolved_at is not None

    def test_scanner_uses_one_stat_for_free_space_reservations_and_inodes(self, tmp_path: Path) -> None:
        root = tmp_path / "checkout"
        marker = ResourcePressureMarker.load()
        marker.reclaim_blocked_since = timezone.now()
        marker.save(update_fields=["reclaim_blocked_since"])
        with (
            patch(f"{_MODULE}.worktree_root", return_value=root),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=20.0),
            patch(
                f"{_MODULE}.os.statvfs",
                side_effect=[_disk_stat(16, reserved_gb=9, inodes_free_percent=80), OSError(errno.EIO, "disk offline")],
            ) as read,
        ):
            signals = ResourcePressureScanner().scan()
        status = next(signal for signal in signals if signal.kind == "resource.reclaim_blocked")
        assert status.payload["reserved_gb"] == pytest.approx(9.0)
        assert status.payload["inodes_free_percent"] == pytest.approx(80.0)
        read.assert_called_once_with(str(root))


class LinuxRamMeasurementTests(TestCase):
    """The reader is ``/proc/meminfo``'s ``MemAvailable``.

    A reader that returned ``None`` on every pass skipped the whole RAM ladder on the
    platform this deployment actually runs on.
    """

    def setUp(self) -> None:
        super().setUp()
        # The real test container HAS a cgroup cap; pin it away so these cases
        # isolate the machine-scope reader (the cgroup floor has its own class).
        self.enterContext(patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", return_value=None))

    def _meminfo_file(self, body: str) -> str:
        path = Path(self.enterContext(TemporaryDirectory())) / "meminfo"
        path.write_text(body, encoding="utf-8")
        return str(path)

    def _read_with(self, body: str) -> float | None:
        with patch(f"{_RAM_PROBE}._MEMINFO_PATH", self._meminfo_file(body)):
            return read_ram_avail_gb()

    def test_reads_mem_available_not_mem_free(self) -> None:
        """MemAvailable already credits reclaimable page cache — MemFree understates by 4x here."""
        assert self._read_with(_MEMINFO_HEALTHY) == pytest.approx(20971520 * 1024 / _GIB)

    def test_reads_critical_figure(self) -> None:
        assert self._read_with(_MEMINFO_CRITICAL) == pytest.approx(1.0, abs=0.001)

    def test_meminfo_without_mem_available_returns_none(self) -> None:
        assert self._read_with("MemTotal:       31457280 kB\nMemFree:          204800 kB\n") is None

    def test_unreadable_meminfo_returns_none(self) -> None:
        with patch(f"{_RAM_PROBE}._MEMINFO_PATH", "/nonexistent/meminfo"):
            assert read_ram_avail_gb() is None


class CgroupHeadroomTests(TestCase):
    """A capped container OOMs at its OWN ceiling while the host still looks roomy.

    This is the scope the worker actually died in: a 23 GB ``memory.max`` on a
    30 GB box. Reading only the machine figure left every rung of the ladder an
    order of magnitude away from the failure it was filed after.
    """

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch(f"{_MODULE}.linux_mem_available_kb", return_value=15 * 1024 * 1024))
        # The real test container HAS a memory.stat; pin the credit so these cases
        # isolate the limit/current arithmetic (the correction has its own case below).
        self.enterContext(patch(f"{_RAM_SCOPE}.cgroup_v2_reclaimable_mib", return_value=0))

    def _read_with_cgroup(self, *, limit_mib: int | None, current_mib: int | None) -> float | None:
        with patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", side_effect=[limit_mib, current_mib]):
            return read_ram_avail_gb()

    def test_cgroup_headroom_floors_a_roomy_host(self) -> None:
        """15 GB free on the box, 0.5 GB left in the cgroup — the binding figure is 0.5."""
        avail = self._read_with_cgroup(limit_mib=23000, current_mib=22488)
        assert avail == pytest.approx(512 / 1024, abs=0.001)

    def test_roomy_cgroup_does_not_inflate_a_tight_host(self) -> None:
        avail = self._read_with_cgroup(limit_mib=64000, current_mib=1000)
        assert avail == pytest.approx(15.0, abs=0.001)

    def test_exhausted_cgroup_is_zero_not_unbounded(self) -> None:
        assert self._read_with_cgroup(limit_mib=23000, current_mib=23000) == pytest.approx(0.0)

    def test_uncapped_cgroup_falls_back_to_the_machine_figure(self) -> None:
        assert self._read_with_cgroup(limit_mib=None, current_mib=None) == pytest.approx(15.0, abs=0.001)

    def test_full_cgroup_on_a_healthy_host_trips_the_ladder(self) -> None:
        with (
            patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", side_effect=[23000, 22800]),
            _stub_disk(100.0),
        ):
            signals = ResourcePressureScanner().scan()
        ram = [s for s in signals if s.payload.get("resource") == "ram"]
        assert ram, "a cgroup with 0.2 GB left must fire even though the host has 15 GB"
        assert ram[0].kind == "resource.cleanup_needed"


class CgroupReclaimableCacheTests(TestCase):
    """This reader and the admission governor's share one cgroup arithmetic.

    ``memory.current`` charges page cache, so after a day of ``-n auto`` suites a cgroup
    holding tens of GB of cache read as full and this scanner DMed the owner a CRITICAL
    on a box with the memory genuinely free.
    """

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch(f"{_MODULE}.linux_mem_available_kb", return_value=30 * 1024 * 1024))

    def _read_with_cache(self, *, reclaimable_mib: int) -> float | None:
        with (
            patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", side_effect=[23000, 22800]),
            patch(f"{_RAM_SCOPE}.cgroup_v2_reclaimable_mib", return_value=reclaimable_mib),
        ):
            return read_ram_avail_gb()

    def test_cache_charged_to_the_cgroup_is_credited_back(self) -> None:
        assert self._read_with_cache(reclaimable_mib=0) == pytest.approx(200 / 1024, abs=0.001)
        assert self._read_with_cache(reclaimable_mib=10240) == pytest.approx(10440 / 1024, abs=0.001)

    def test_a_cache_saturated_cgroup_no_longer_fires_critical(self) -> None:
        with (
            patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", side_effect=[23000, 22800]),
            patch(f"{_RAM_SCOPE}.cgroup_v2_reclaimable_mib", return_value=20 * 1024),
            _stub_disk(100.0),
        ):
            signals = ResourcePressureScanner().scan()
        assert [s for s in signals if s.payload.get("resource") == "ram"] == []


class ThisHostRamMeasurementTests(TestCase):
    def test_this_host_can_answer(self) -> None:
        """A probe that cannot answer on the host it runs on is a defect itself."""
        assert read_ram_avail_gb() is not None, "the RAM ladder is inert on this host"


class _ScannerHarness(TestCase):
    """Shared helper that stubs the two measurement functions on the scanner."""

    def _scan_with(
        self,
        *,
        disk_gb: float,
        ram_gb: float,
        scanner: ResourcePressureScanner | None = None,
    ) -> list:
        # A fresh local rather than rebinding the optional parameter: rebinding leaves
        # the declared ``| None`` in force for a type checker, so ``.scan()`` reads as a
        # call on ``None``.
        subject = scanner or ResourcePressureScanner()
        with (
            _stub_disk(disk_gb),
            patch("teatree.loop.scanners.resource_pressure.read_ram_avail_gb", return_value=ram_gb),
        ):
            return subject.scan()


class ClassificationTests(_ScannerHarness):
    """The L0/L1/L2 decision ladder on absolute readings."""

    def test_normal_both_above_warn_emits_nothing(self) -> None:
        signals = self._scan_with(disk_gb=100.0, ram_gb=10.0)
        assert signals == []

    def test_build_headroom_triggers_reclaim_before_the_ordinary_user_cliff(self) -> None:
        signals = self._scan_with(disk_gb=16.0, ram_gb=10.0)
        disk = next(s for s in signals if s.payload.get("resource") == "disk")
        assert disk.kind == "resource.cleanup_needed"
        assert "< 17.0 GB" in disk.summary

    def test_apfs_trap_low_free_classifies_critical_not_normal(self) -> None:
        """7 G free on a 460 G APFS container is CRITICAL — proves absolute, not percent."""
        signals = self._scan_with(disk_gb=7.0, ram_gb=10.0)
        kinds = [s.kind for s in signals]
        assert "resource.cleanup_needed" in kinds
        disk_sig = next(s for s in signals if s.payload.get("resource") == "disk")
        assert disk_sig.payload["level"] == "critical"

    def test_disk_warn_band_is_advisory_only(self) -> None:
        signals = self._scan_with(disk_gb=18.0, ram_gb=10.0)
        assert len(signals) == 1
        assert signals[0].kind == "resource.pressure_warn"
        assert signals[0].payload["resource"] == "disk"

    def test_ram_warn_band_is_advisory_only(self) -> None:
        signals = self._scan_with(disk_gb=100.0, ram_gb=2.4)
        assert len(signals) == 1
        assert signals[0].kind == "resource.pressure_warn"
        assert signals[0].payload["resource"] == "ram"

    def test_disk_warns_below_twenty_five_gb_and_stays_silent_above(self) -> None:
        assert [s.payload["resource"] for s in self._scan_with(disk_gb=24.9, ram_gb=10.0)] == ["disk"]
        assert self._scan_with(disk_gb=25.1, ram_gb=10.0) == []

    def test_ram_warns_below_three_gb_and_stays_silent_above(self) -> None:
        assert [s.payload["resource"] for s in self._scan_with(disk_gb=100.0, ram_gb=2.9)] == ["ram"]
        assert self._scan_with(disk_gb=100.0, ram_gb=3.1) == []

    def test_ram_critical_emits_cleanup_needed(self) -> None:
        signals = self._scan_with(disk_gb=100.0, ram_gb=1.0)
        assert any(s.kind == "resource.cleanup_needed" and s.payload["resource"] == "ram" for s in signals)

    def test_both_critical_emits_two_cleanup_signals(self) -> None:
        signals = self._scan_with(disk_gb=5.0, ram_gb=1.0)
        resources = sorted(s.payload["resource"] for s in signals if s.kind == "resource.cleanup_needed")
        assert resources == ["disk", "ram"]


class InodeLadderTests(TestCase):
    """A volume out of inodes fails every write with bytes to spare, so the ladder must read both."""

    def _scan(self, *, inodes_free_percent: float | None) -> list:
        with (
            _stub_disk(100.0, inodes_free_percent=inodes_free_percent),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=10.0),
            patch(f"{_MODULE}.cgroup_memory_probe_inert", return_value=False),
        ):
            return ResourcePressureScanner().scan()

    def test_an_inode_shortage_with_bytes_to_spare_runs_the_disk_reclaim(self) -> None:
        signals = self._scan(inodes_free_percent=0.0)

        disk = next(s for s in signals if s.kind == "resource.cleanup_needed")
        assert disk.payload["resource"] == "disk"
        assert disk.payload["inodes_free_percent"] == pytest.approx(0.0)
        assert "0.0% inodes free" in disk.summary
        assert ResourcePressureMarker.load().last_disk_inodes_free_percent == pytest.approx(0.0)

    def test_inodes_above_the_floor_stay_silent(self) -> None:
        assert self._scan(inodes_free_percent=60.0) == []

    def test_an_unmeasured_inode_count_never_reads_as_empty(self) -> None:
        assert self._scan(inodes_free_percent=None) == []

    def test_the_inode_floor_is_ten_percent(self) -> None:
        assert any(s.kind == "resource.cleanup_needed" for s in self._scan(inodes_free_percent=9.0))
        assert self._scan(inodes_free_percent=11.0) == []


class LinuxRamLadderTests(TestCase):
    """The RAM ladder fires end-to-end on a Linux host below its thresholds.

    The disk reader is stubbed (a real fill-up can't be staged); the RAM figure
    comes through the REAL reader off a real ``/proc/meminfo``-shaped file, so
    this covers the reader, the dispatch, and the classification together.
    """

    def _scan_at(self, body: str) -> list:
        path = Path(self.enterContext(TemporaryDirectory())) / "meminfo"
        path.write_text(body, encoding="utf-8")
        with (
            patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", return_value=None),
            patch(f"{_MODULE}.cgroup_memory_probe_inert", return_value=False),
            patch(f"{_RAM_PROBE}._MEMINFO_PATH", str(path)),
            _stub_disk(100.0),
        ):
            return ResourcePressureScanner().scan()

    def test_below_critical_mem_available_emits_ram_cleanup(self) -> None:
        signals = self._scan_at(_MEMINFO_CRITICAL)
        ram = [s for s in signals if s.payload.get("resource") == "ram"]
        assert ram, f"no RAM signal at 1 GB available — the ladder is inert; got {[s.kind for s in signals]}"
        assert ram[0].kind == "resource.cleanup_needed"
        assert ram[0].payload["level"] == "critical"
        assert ram[0].payload["free_gb"] == pytest.approx(1.0, abs=0.001)

    def test_warn_band_mem_available_emits_ram_advisory(self) -> None:
        warn_band = _MEMINFO_CRITICAL.replace("MemAvailable:    1048576 kB", "MemAvailable:    2097152 kB")
        signals = self._scan_at(warn_band)
        ram = [s for s in signals if s.payload.get("resource") == "ram"]
        assert ram, "no RAM signal at 2 GB available — the WARN ladder is inert"
        assert ram[0].kind == "resource.pressure_warn"

    def test_healthy_mem_available_stays_silent(self) -> None:
        assert self._scan_at(_MEMINFO_HEALTHY) == []

    def test_measured_figure_reaches_the_marker(self) -> None:
        self._scan_at(_MEMINFO_HEALTHY)
        assert ResourcePressureMarker.load().last_ram_avail_gb == pytest.approx(20971520 * 1024 / _GIB)


class RamProbeInertTests(TestCase):
    """A probe that cannot answer on this host must SAY so, never report nothing.

    An unprotected box has to be distinguishable from a healthy one: silently
    returning zero signals is what let a Linux deployment run for months with the
    RAM half of the scanner structurally switched off.
    """

    def _scan_without_ram_reader(self, *, disk_gb: float | None = 100.0) -> list:
        with (
            patch(f"{_RAM_SCOPE}.cgroup_v2_memory_mib", return_value=None),
            patch(f"{_RAM_PROBE}._MEMINFO_PATH", "/nonexistent/meminfo"),
            _stub_disk(disk_gb),
        ):
            return ResourcePressureScanner().scan()

    def test_no_ram_reader_emits_probe_inert(self) -> None:
        signals = self._scan_without_ram_reader()
        assert [s.kind for s in signals] == ["resource.probe_inert"], (
            f"an inert RAM ladder must be reported, got {[s.kind for s in signals]}"
        )
        assert signals[0].payload["resource"] == "ram"

    def test_inert_reason_names_the_real_cause(self) -> None:
        """An operator must not chase platform support when the file simply failed to read."""
        signals = self._scan_without_ram_reader()
        assert signals[0].payload["reason"] == "/proc/meminfo unreadable and no cgroup memory limit"

    def test_inert_signal_accompanies_a_disk_critical(self) -> None:
        """The inert notice must not be dropped when the disk half of the ladder does fire."""
        signals = self._scan_without_ram_reader(disk_gb=5.0)
        assert [s.kind for s in signals] == ["resource.probe_inert", "resource.cleanup_needed"]
        assert signals[1].payload["resource"] == "disk"

    def test_inert_signal_accompanies_a_disk_warn(self) -> None:
        signals = self._scan_without_ram_reader(disk_gb=18.0)
        assert [s.kind for s in signals] == ["resource.probe_inert", "resource.pressure_warn"]

    def test_probe_inert_when_no_resource_is_readable(self) -> None:
        """Both ladders inert means TWO notices — one signal cannot stand in for two dead probes."""
        signals = self._scan_without_ram_reader(disk_gb=None)
        assert [s.kind for s in signals] == ["resource.probe_inert", "resource.probe_inert"]
        assert [s.payload["resource"] for s in signals] == ["disk", "ram"]

    def test_inert_probe_never_reads_as_zero_available(self) -> None:
        """An unanswerable probe must never trip a CRITICAL freeing pass — that is the opposite of fail-safe."""
        signals = self._scan_without_ram_reader()
        assert all(s.kind != "resource.cleanup_needed" for s in signals)
        assert ResourcePressureMarker.load().consecutive_critical == 0

    def test_unreadable_ram_is_recorded_as_null_not_infinity(self) -> None:
        self._scan_without_ram_reader()
        marker = ResourcePressureMarker.load()
        assert marker.last_ram_avail_gb is None
        assert marker.last_disk_free_gb == pytest.approx(100.0)

    def test_readable_ram_emits_no_inert_signal(self) -> None:
        with (
            _stub_disk(100.0),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=10.0),
        ):
            assert ResourcePressureScanner().scan() == []


class ThresholdBoundaryTests(_ScannerHarness):
    """Free exactly AT the crit threshold is NOT critical; one step below IS."""

    def test_disk_exactly_at_crit_is_not_critical(self) -> None:
        signals = self._scan_with(disk_gb=17.0, ram_gb=100.0)
        # The computed 17 GiB floor is the boundary when the configured floor is 10 GiB.
        assert all(s.kind != "resource.cleanup_needed" for s in signals)

    def test_disk_just_below_crit_is_critical(self) -> None:
        signals = self._scan_with(disk_gb=16.99, ram_gb=100.0)
        assert any(s.kind == "resource.cleanup_needed" for s in signals)

    def test_disk_exactly_at_warn_is_not_warn(self) -> None:
        signals = self._scan_with(disk_gb=25.0, ram_gb=100.0)
        assert signals == []

    def test_ram_exactly_at_crit_is_not_critical(self) -> None:
        signals = self._scan_with(disk_gb=100.0, ram_gb=1.5)
        assert all(s.kind != "resource.cleanup_needed" for s in signals)

    def test_ram_just_below_crit_is_critical(self) -> None:
        signals = self._scan_with(disk_gb=100.0, ram_gb=1.49)
        assert any(s.kind == "resource.cleanup_needed" for s in signals)


class CadenceGateTests(_ScannerHarness):
    """Measurement is throttled to once per ``cadence_minutes``."""

    def test_recent_measurement_short_circuits_scan(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_run_at = timezone.now() - _dt.timedelta(minutes=2)
        marker.save(update_fields=["last_run_at"])

        scanner = ResourcePressureScanner(cadence_minutes=5)
        signals = self._scan_with(disk_gb=5.0, ram_gb=1.0, scanner=scanner)
        assert signals == []

    def test_elapsed_cadence_runs_measurement(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_run_at = timezone.now() - _dt.timedelta(minutes=10)
        marker.save(update_fields=["last_run_at"])

        scanner = ResourcePressureScanner(cadence_minutes=5)
        signals = self._scan_with(disk_gb=5.0, ram_gb=1.0, scanner=scanner)
        assert any(s.kind == "resource.cleanup_needed" for s in signals)

    def test_measurement_persisted_to_marker(self) -> None:
        self._scan_with(disk_gb=42.0, ram_gb=7.5)
        marker = ResourcePressureMarker.load()
        assert marker.last_disk_free_gb == pytest.approx(42.0)
        assert marker.last_ram_avail_gb == pytest.approx(7.5)
        assert marker.last_run_at is not None


class FreeingRateLimitTests(_ScannerHarness):
    """A freeing pass runs at most once per ``min_free_interval_minutes`` (anti-thrash)."""

    def test_recent_free_downgrades_critical_to_advisory(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_freed_at = timezone.now() - _dt.timedelta(minutes=5)
        marker.save(update_fields=["last_freed_at"])

        scanner = ResourcePressureScanner(min_free_interval_minutes=30)
        signals = self._scan_with(disk_gb=5.0, ram_gb=1.0, scanner=scanner)
        # Still surfaced (the user sees the pressure) but NO second cleanup kicked off.
        assert signals, "critical pressure should still surface"
        assert all(s.kind != "resource.cleanup_needed" for s in signals)
        assert all(s.kind == "resource.pressure_warn" for s in signals)

    def test_elapsed_free_interval_allows_cleanup(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_freed_at = timezone.now() - _dt.timedelta(minutes=45)
        marker.save(update_fields=["last_freed_at"])

        scanner = ResourcePressureScanner(min_free_interval_minutes=30)
        signals = self._scan_with(disk_gb=5.0, ram_gb=1.0, scanner=scanner)
        assert any(s.kind == "resource.cleanup_needed" for s in signals)


class ConsecutiveCriticalTests(_ScannerHarness):
    """The sustained-CRITICAL-RAM counter increments and resets."""

    def test_ram_critical_increments_counter(self) -> None:
        self._scan_with(disk_gb=100.0, ram_gb=1.0)
        assert ResourcePressureMarker.load().consecutive_critical == 1

    def test_consecutive_ram_critical_accumulates(self) -> None:
        scanner = ResourcePressureScanner(cadence_minutes=0)
        self._scan_with(disk_gb=100.0, ram_gb=1.0, scanner=scanner)
        self._scan_with(disk_gb=100.0, ram_gb=1.0, scanner=scanner)
        assert ResourcePressureMarker.load().consecutive_critical == 2

    def test_ram_recovery_resets_counter(self) -> None:
        scanner = ResourcePressureScanner(cadence_minutes=0)
        self._scan_with(disk_gb=100.0, ram_gb=1.0, scanner=scanner)
        self._scan_with(disk_gb=100.0, ram_gb=10.0, scanner=scanner)
        assert ResourcePressureMarker.load().consecutive_critical == 0

    def test_cleanup_payload_carries_consecutive_count(self) -> None:
        scanner = ResourcePressureScanner(cadence_minutes=0)
        self._scan_with(disk_gb=100.0, ram_gb=1.0, scanner=scanner)
        signals = self._scan_with(disk_gb=100.0, ram_gb=1.0, scanner=scanner)
        ram_sig = next(s for s in signals if s.payload.get("resource") == "ram")
        assert ram_sig.payload["consecutive_critical"] == 2


class MeasurementUnavailableTests(TestCase):
    """An unmeasurable resource never trips CRITICAL — but the RAM half is no longer silent."""

    def _scan_with_reads(self, *, disk: float | None, ram: float | None) -> list:
        with (
            _stub_disk(disk),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=ram),
        ):
            return ResourcePressureScanner().scan()

    def test_both_measurements_none_reports_both_ladders_inert(self) -> None:
        signals = self._scan_with_reads(disk=None, ram=None)
        assert [s.payload["resource"] for s in signals] == ["disk", "ram"]
        assert {s.kind for s in signals} == {"resource.probe_inert"}

    def test_missing_ram_read_does_not_trip_critical(self) -> None:
        """A missing RAM read must not spuriously trip a CRITICAL freeing pass."""
        signals = self._scan_with_reads(disk=100.0, ram=None)
        assert all(s.kind != "resource.cleanup_needed" for s in signals)

    def test_missing_disk_read_still_classifies_ram_and_says_the_disk_probe_is_inert(self) -> None:
        signals = self._scan_with_reads(disk=None, ram=1.0)
        assert [s.payload["resource"] for s in signals] == ["disk", "ram"]
        assert [s.kind for s in signals] == ["resource.probe_inert", "resource.cleanup_needed"]


class CleanupPayloadTests(_ScannerHarness):
    """The cleanup signal carries the reading, never configuration."""

    def test_unrecovered_pressure_reports_free_and_last_reclaimed_on_statusline(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.reclaim_blocked_since = timezone.now()
        marker.last_reclaimed_gb = 1.25
        marker.save(update_fields=["reclaim_blocked_since", "last_reclaimed_gb"])

        with _stub_disk(16.0, reserved_gb=9.6), patch(f"{_MODULE}.read_ram_avail_gb", return_value=100.0):
            signals = ResourcePressureScanner().scan()

        status = next(signal for signal in signals if signal.kind == "resource.reclaim_blocked")
        assert "16.0 GB free" in status.summary
        assert "9.6 GB reserved" in status.summary
        assert "1.25 GB" in status.summary
        assert dispatch([status])[0].zone == "action_needed"

    def test_the_payload_carries_the_reading_and_no_configuration(self) -> None:
        signals = self._scan_with(disk_gb=5.0, ram_gb=100.0)
        disk_sig = next(s for s in signals if s.kind == "resource.cleanup_needed")

        assert set(disk_sig.payload) == {"resource", "free_gb", "level", "inodes_free_percent", "consecutive_critical"}


class ResilienceTests(_ScannerHarness):
    """A marker load failure reaches the tick's error surface instead of reading as a quiet box."""

    def test_a_marker_load_failure_reaches_the_tick_error_surface(self) -> None:
        with patch(
            "teatree.core.models.resource_pressure_marker.ResourcePressureMarker.load",
            side_effect=RuntimeError("db down"),
        ):
            _, signals, error = _run_job(_ScannerJob(scanner=ResourcePressureScanner(), overlay=""))
        assert (signals, error) == ([], "RuntimeError: db down")


class MarkerSwallowTests(_ScannerHarness):
    """Persistence failures inside the scan are swallowed, never crash the tick."""

    def test_record_measurement_failure_is_swallowed(self) -> None:
        with patch(
            "teatree.core.models.resource_pressure_marker.ResourcePressureMarker.record_measurement",
            side_effect=RuntimeError("write failed"),
        ):
            # Classification still proceeds even though the measurement persist failed.
            signals = self._scan_with(disk_gb=5.0, ram_gb=100.0)
        assert any(s.kind == "resource.cleanup_needed" for s in signals)

    def test_consecutive_critical_save_failure_is_swallowed(self) -> None:
        marker = ResourcePressureMarker.load()
        with patch.object(type(marker), "save", side_effect=RuntimeError("db down")):
            # _track_consecutive_critical's save raises — swallowed, scan returns.
            scanner = ResourcePressureScanner()
            with (
                _stub_disk(100.0),
                patch("teatree.loop.scanners.resource_pressure.read_ram_avail_gb", return_value=1.0),
                patch(
                    "teatree.core.models.resource_pressure_marker.ResourcePressureMarker.load",
                    return_value=marker,
                ),
            ):
                signals = scanner.scan()
        assert any(s.kind == "resource.cleanup_needed" for s in signals)


class MarkerStrTests(TestCase):
    def test_str_includes_resource_figures(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_disk_free_gb = 12.5
        marker.last_ram_avail_gb = 3.2
        assert "12.5gb" in str(marker)
        assert "3.2gb" in str(marker)


class ScannerNameTests(TestCase):
    def test_name_is_resource_pressure(self) -> None:
        assert ResourcePressureScanner().name == "resource_pressure"


class FreeSpaceTargetTests(TestCase):
    """Below the free-space target the scanner asks for the safe ladder, well before the critical floor."""

    def _scan(self, *, disk: float, target: float = DISK_FREE_TARGET_GB) -> list:
        with (
            patch(f"{_MODULE}.DISK_FREE_TARGET_GB", target),
            _stub_disk(disk),
            patch(f"{_MODULE}.read_ram_avail_gb", return_value=20.0),
        ):
            return ResourcePressureScanner().scan()

    def _cleanup(self, signals: list) -> list:
        return [s for s in signals if s.kind == "resource.cleanup_needed" and s.payload["resource"] == "disk"]

    def test_the_reclaim_keeps_sixty_gb_free(self) -> None:
        assert [s.payload["level"] for s in self._cleanup(self._scan(disk=59.0))] == ["target"]
        assert self._cleanup(self._scan(disk=61.0)) == []

    def test_free_space_under_the_target_asks_for_a_reclaim_pass(self) -> None:
        (signal,) = self._cleanup(self._scan(disk=60.0, target=100.0))

        assert signal.payload["level"] == "target"
        assert "target 100 GB" in signal.summary

    def test_free_space_at_the_target_asks_for_nothing(self) -> None:
        assert self._cleanup(self._scan(disk=100.0, target=100.0)) == []

    def test_a_cycle_part_way_continues_until_the_margin_above_the_target(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.disk_reclaim_worktree_cursor = 42
        marker.save(update_fields=["disk_reclaim_worktree_cursor"])

        assert self._cleanup(self._scan(disk=105.0, target=100.0))
        marker = ResourcePressureMarker.load()
        marker.last_run_at = None
        marker.save(update_fields=["last_run_at"])
        assert self._cleanup(self._scan(disk=111.0, target=100.0)) == []

    def test_the_freeing_rate_limit_still_spaces_the_passes(self) -> None:
        marker = ResourcePressureMarker.load()
        marker.last_freed_at = timezone.now()
        marker.save(update_fields=["last_freed_at"])

        assert self._cleanup(self._scan(disk=60.0, target=100.0)) == []
