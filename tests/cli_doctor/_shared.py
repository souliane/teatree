"""Shared staging helpers for the t3 doctor test package.

Lifted verbatim from the former monolithic ``tests/test_cli_doctor.py``.
The home-sandbox stager, the DB-home ``overlays``
registry seeder (the legacy file tier is removed — the registry is read via
the Django-free ``cold_reader`` at the control database URL), and the fake-entry-point
/ editable-map builders every focused doctor test relies on, relocated so each
split module imports them instead of redefining them.
"""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from teatree.quality.durations_file import DURATIONS_PATH
from tests._backup_artifacts import write_backup_artifact
from tests._control_store import ControlStore
from tests._overlay_answer import answer_overlays, overlay_entry_point

STAND_IN_OVERLAY = "tests.teatree_core.gates._two_overlay_registry:SiblingOverlay"


def _seed_overlays(control_store: ControlStore, monkeypatch: pytest.MonkeyPatch, overlays: dict[str, object]) -> None:
    """Seed the DB-home ``overlays`` registry in the control store.

    Overlay discovery reads the registry through the Django-free ``cold_reader``
    at the control database URL, so an overlay-shaped doctor test stages the overlay here, answered
    as an overlay entry point of the same name (a row alone is not an overlay).
    """
    answer_overlays(monkeypatch, *(overlay_entry_point(name, STAND_IN_OVERLAY) for name in overlays))
    control_store.set_setting("overlays", overlays)


def _stage_home(tmp_path: Path, monkeypatch) -> Path:
    """Isolate overlay discovery under ``tmp_path``.

    - Redirects ``Path.home()`` to ``tmp_path`` so ``~/.claude/...`` lookups are sandboxed.
    - Makes core find no overlay, so the suite's own overlay (``t3-teatree``)
        does not leak into ``discover_overlays()`` / ``discover_active_overlay()``.
    - Moves cwd under ``tmp_path`` so ``_discover_from_manage_py`` cannot climb into
        the real teatree checkout.
    - Points ``FACTORY_SRC_DIR`` at a staged checkout so the shard-durations checks judge a
        controlled tree. A neutral cwd is not enough: repo resolution falls through
        to ``FACTORY_SRC_DIR`` and then to the installed editable source, so a staged run
        judged the developer's own recorded durations and failed on their real
        coverage. The check runs for REAL against the staged tree — stubbing the
        measurement out instead is how a check quietly stops being exercised here.
    - Points ``T3_CONTROL_DB_DIR`` at a staged readable directory, so the control
        state (spool, master key, live-federation dir) resolves under a directory this
        test owns instead of the venue's volume.
    - Writes a one-hour-old backup artifact into the data dir, so the control-DB backup
        check judges a healthy install instead of reporting the box's missing backup.
    """
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    answer_overlays(monkeypatch)
    monkeypatch.setenv("FACTORY_SRC_DIR", str(_stage_healthy_shard_durations(tmp_path)))
    write_backup_artifact(timedelta(hours=1))
    monkeypatch.setenv("T3_CONTROL_DB_DIR", str(_stage_control_db_dir(tmp_path)))
    neutral = tmp_path / "_neutral_cwd"
    neutral.mkdir(exist_ok=True)
    monkeypatch.chdir(neutral)
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    return tmp_path


def _stage_control_db_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "_staged_control_db"
    directory.mkdir(exist_ok=True)
    return directory


def _stage_healthy_shard_durations(tmp_path: Path) -> Path:
    repo = tmp_path / "_staged_repo"
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / DURATIONS_PATH).parent.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "teatree"\n', encoding="utf-8")  # the source tree is one
    (repo / "tests" / "test_staged.py").write_text("def test_staged() -> None:\n    pass\n", encoding="utf-8")
    (repo / DURATIONS_PATH).write_text(json.dumps({"tests/test_staged.py": 1.0}), encoding="utf-8")
    return repo


def _fake_entry_point(dist_name: str = "my-overlay") -> object:
    """Return a fake ``importlib.metadata.EntryPoint`` with ``dist.name``.

    A real ``EntryPoint`` also carries a ``value`` (the overlay class path),
    which overlay discovery reads (``discover_overlays``); the fake provides a
    plausible one so the entry-point branch resolves without an attribute error.
    """
    dist = type("_FakeDist", (), {"name": dist_name})()
    return type(
        "_FakeEP",
        (),
        {"name": f"t3-{dist_name}", "value": f"{dist_name}.overlay:Overlay", "dist": dist},
    )()


def _editable_map(**dists: tuple[bool, str]):
    """Build an ``editable_info`` side_effect from a ``dist_name -> (editable, url)`` map."""

    def side_effect(dist_name: str) -> tuple[bool, str]:
        return dists.get(dist_name, (False, ""))

    return side_effect
