# test-path: cross-cutting
"""The hand-off mirror is a fixed path under the data dir the worker container and the host share."""

from pathlib import Path

import pytest

from teatree.config import handover_mirror_path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME", "T3_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)


def test_it_defaults_under_the_home_data_dir(tmp_path: Path) -> None:
    assert handover_mirror_path() == tmp_path / "home" / ".local" / "share" / "teatree" / "handover" / "latest.md"


def test_xdg_data_home_moves_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert handover_mirror_path() == tmp_path / "data" / "teatree" / "handover" / "latest.md"


def test_t3_data_dir_wins_over_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("T3_DATA_DIR", "/srv/shared/teatree")
    assert handover_mirror_path() == Path("/srv/shared/teatree/handover/latest.md")
