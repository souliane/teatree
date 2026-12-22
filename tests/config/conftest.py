"""Module-level fixtures for the teatree config test package.

Every setting is DB-home now: a test seeds the ``overlays`` / ``e2e_repos`` registries and other
cold-read keys through the ``control_store`` fixture, with no config file.
"""

from pathlib import Path

import pytest

from tests._overlay_answer import answer_overlays


@pytest.fixture
def no_installed_overlays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make core find no overlay, so the suite's own overlay cannot shadow the seeded fixtures."""
    answer_overlays(monkeypatch)


@pytest.fixture
def elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the test from a cwd free of ``manage.py`` ancestors."""
    away = tmp_path / "no_manage"
    away.mkdir()
    monkeypatch.chdir(away)
    return away
