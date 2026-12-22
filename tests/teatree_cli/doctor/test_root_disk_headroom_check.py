"""``_check_root_disk_headroom`` — the `t3 doctor` root-filesystem fill guard.

The gap this closes: the resource probes covered the ``/tmp`` tmpfs and the
container memory cap, and nothing measured the root filesystem — so a box that
climbed to 96% and then 97% full reported a clean doctor the whole way. Unlike its
siblings this one is PERCENT-aware, because a fixed free-GB floor says nothing on
its own: 10 GB free is comfortable on a 100 GB disk and terminal on a 2 TB one.

``statvfs`` is stubbed so each band is exercised independently of the host's real
root filesystem.
"""

import os
from unittest.mock import patch

import pytest

from teatree.cli.doctor.checks_resources import _check_root_disk_headroom


@pytest.fixture(autouse=True)
def _no_real_consumer_probe():
    with patch("teatree.cli.doctor.checks_resources.disk_consumers.summary", return_value="all unknown"):
        yield


class _FakeStatvfs:
    """A ``statvfs`` result modelling a filesystem at *used_pct* of *total_gib*."""

    def __init__(self, *, total_gib: int, used_pct: int, inodes_free_pct: int = 90) -> None:
        self.f_frsize = 1024**3
        self.f_blocks = total_gib
        self.f_bavail = total_gib - total_gib * used_pct // 100
        self.f_files = 19_660_800
        self.f_favail = self.f_files * inodes_free_pct // 100


class TestRootDiskHeadroomCheck:
    def test_critical_alarm_names_the_measured_top_consumers(self, capsys) -> None:
        with (
            patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=96)),
            patch(
                "teatree.cli.doctor.checks_resources.disk_consumers.summary",
                return_value="Docker build cache 12.0 GiB; worktrees/env dirs 7.0 GiB; control DB 1.0 GiB",
            ),
        ):
            assert _check_root_disk_headroom() is False
        output = capsys.readouterr().out
        assert "Docker build cache 12.0 GiB" in output
        assert "worktrees/env dirs 7.0 GiB" in output
        assert "control DB 1.0 GiB" in output

    def test_fails_at_the_critical_band(self, capsys) -> None:
        """The band the host sat in unnoticed while every probe reported green."""
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=96)):
            assert _check_root_disk_headroom() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "96% used" in out
        assert "workspace clean-all" in out

    def test_warns_at_the_warn_band(self, capsys) -> None:
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=88)):
            assert _check_root_disk_headroom() is True
        out = capsys.readouterr().out
        assert "WARN" in out
        assert "88% used" in out

    def test_silent_with_headroom(self, capsys) -> None:
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=40)):
            assert _check_root_disk_headroom() is True
        assert capsys.readouterr().out == ""

    def test_a_small_disk_at_the_same_percent_still_fires(self, capsys) -> None:
        """Percent, not free-GB: 4 GB free on a 100 GB disk is the same trouble as 9 GB on 235 GB.

        Under the absolute-GB thresholds this case reads as fine (4 GB free clears
        no band it is compared against), which is exactly why the alarm is
        percent-shaped.
        """
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=100, used_pct=96)):
            assert _check_root_disk_headroom() is False
        assert "FAIL" in capsys.readouterr().out

    def test_thresholds_are_overridable(self, capsys, monkeypatch) -> None:
        monkeypatch.setenv("FACTORY_DISK_WARN_PERCENT", "30")
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=40)):
            assert _check_root_disk_headroom() is True
        assert "WARN" in capsys.readouterr().out

    def test_an_unreadable_filesystem_is_a_silent_pass(self, capsys) -> None:
        """Crash-proof, like its siblings — a diagnostic never aborts the doctor run."""
        with patch.object(os, "statvfs", side_effect=OSError("nope")):
            assert _check_root_disk_headroom() is True
        assert capsys.readouterr().out == ""

    def test_a_zero_sized_filesystem_is_a_silent_pass(self, capsys) -> None:
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=0, used_pct=0)):
            assert _check_root_disk_headroom() is True
        assert capsys.readouterr().out == ""

    def test_a_volume_out_of_inodes_fails_with_bytes_to_spare(self, capsys) -> None:
        """A volume with no free inodes fails every new file, so it fails the check with bytes to spare."""
        with patch.object(os, "statvfs", return_value=_FakeStatvfs(total_gib=235, used_pct=40, inodes_free_pct=0)):
            assert _check_root_disk_headroom() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "0.0% of its inodes free" in out
        assert "retention scratch --workspace" in out
