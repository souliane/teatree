import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.utils.durable_file import write_durably


def _own_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "written"
    folder.mkdir()
    return folder


def test_the_file_holds_the_new_text_with_its_mode_and_no_temporary_is_left(tmp_path: Path) -> None:
    target = _own_folder(tmp_path) / "marker.json"
    target.write_text("old", encoding="utf-8")

    write_durably(target, "new", mode=0o640)

    assert target.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert [path.name for path in target.parent.iterdir()] == ["marker.json"]


def test_a_rename_that_fails_keeps_the_old_text_and_removes_the_temporary(tmp_path: Path) -> None:
    target = _own_folder(tmp_path) / "marker.json"
    target.write_text("old", encoding="utf-8")

    with patch.object(Path, "replace", side_effect=OSError("disk full")), pytest.raises(OSError, match="disk full"):
        write_durably(target, "new")

    assert target.read_text(encoding="utf-8") == "old"
    assert [path.name for path in target.parent.iterdir()] == ["marker.json"]
