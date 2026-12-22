from pathlib import Path
from unittest.mock import patch

import pytest

import teatree.config as config_mod
from teatree.cli.overlay import installed_overlay
from teatree.config import OverlayEntry


class TestInstalledOverlay:
    def test_it_is_the_installed_entrys_project_and_name(self, tmp_path: Path) -> None:
        active = OverlayEntry(name="test", overlay_class="test.overlay.TestOverlay", project_path=tmp_path)
        with patch.object(config_mod, "_active_overlay_entry", return_value=active):
            assert installed_overlay() == (tmp_path, "test")

    def test_without_an_installed_overlay_it_is_nothing_whatever_the_cwd_holds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "manage.py").write_text("", encoding="utf-8")
        with patch.object(config_mod, "_active_overlay_entry", return_value=None):
            assert installed_overlay() == (None, "")
