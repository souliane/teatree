from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.utils.disk_probe import read_inodes_free_percent


def test_free_inodes_are_the_share_a_non_root_writer_may_still_create() -> None:
    stats = SimpleNamespace(f_files=19_660_800, f_favail=983_040)
    with patch("teatree.utils.disk_probe.os.statvfs", return_value=stats):
        assert read_inodes_free_percent("/data") == pytest.approx(5.0)


def test_a_volume_that_reports_no_inode_table_is_unmeasured_not_full() -> None:
    with patch("teatree.utils.disk_probe.os.statvfs", return_value=SimpleNamespace(f_files=0, f_favail=0)):
        assert read_inodes_free_percent("/btrfs") is None


def test_an_unreadable_volume_is_unmeasured(tmp_path: Path) -> None:
    assert read_inodes_free_percent(str(tmp_path / "absent")) is None


def test_this_hosts_own_volume_answers(tmp_path: Path) -> None:
    reading = read_inodes_free_percent(str(tmp_path))
    assert reading is None or 0 <= reading <= 100
