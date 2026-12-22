"""Tests for :mod:`teatree.self_install` — the runtime self-DB migrate.

Mirrors ``src/teatree/self_install.py``. The only externals stubbed are the
host-machine ``uv`` / ``t3`` / ``python -m teatree db migrate`` shell-outs (the
runner is injected, or :func:`teatree.utils.run.run_allowed_to_fail` is
patched at the module level).
"""

from dataclasses import dataclass

import click
import pytest

import teatree.self_install as self_install_mod
from teatree.self_install import _migrate_self_db, _self_db_has_pending_migrations, ensure_self_db_migrated


@dataclass
class _Proc:
    """Stand-in CompletedProcess for the host-machine ``uv`` / ``t3`` shell-outs."""

    returncode: int
    stdout: str
    stderr: str


def _which_all(name: str) -> str:
    return f"/usr/bin/{name}"


class TestSelfDbMigrate:
    """Probe + migrate the runtime self-DB in-process."""

    def test_migrate_runs_in_runtime_interpreter_not_uv_directory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def _run(cmd: list[str], **_kw: object) -> _Proc:
            calls.append(cmd)
            return _Proc(0, "No migrations to apply.", "")

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        _migrate_self_db()

        assert len(calls) == 1
        cmd = calls[0]
        assert cmd[0] == self_install_mod.sys.executable, "must use the running interpreter"
        assert cmd[1:] == ["-m", "teatree", "db", "migrate"], f"must be `python -m teatree db migrate`, got {cmd!r}"
        assert "--directory" not in cmd, "must NOT route through `uv --directory <clone>`"

    def test_migrate_does_not_inherit_caller_settings_module(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "worktree_only.settings_local")
        captured: list[dict[str, str]] = []

        def _run(cmd: list[str], *, env: dict[str, str] | None = None, **_kw: object) -> _Proc:
            captured.append(dict(env or {}))
            return _Proc(0, "", "")

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        _migrate_self_db()

        assert captured, "migrate subprocess was not invoked"
        assert captured[0].get("DJANGO_SETTINGS_MODULE") == "teatree.settings"

    def test_migrate_fails_closed_on_failure(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", lambda *a, **k: _Proc(1, "", "locked"))

        with pytest.raises((SystemExit, click.exceptions.Exit)):
            _migrate_self_db()

        assert "self-DB migration" in capsys.readouterr().out

    def test_probe_reports_pending_migrations(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[list[str]] = []

        def _run(cmd: list[str], **_kw: object) -> _Proc:
            calls.append(cmd)
            return _Proc(1, "", "")  # Django `migrate --check` exits 1 when pending

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        assert _self_db_has_pending_migrations() is True
        assert calls[0][-3:] == ["migrate", "--check", "--no-input"]

    def test_probe_reports_clean_when_up_to_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", lambda *a, **k: _Proc(0, "", ""))

        assert _self_db_has_pending_migrations() is False

    def test_ensure_migrates_when_pending(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls: list[list[str]] = []

        def _run(cmd: list[str], **_kw: object) -> _Proc:
            calls.append(cmd)
            if "--check" in cmd:
                return _Proc(1, "", "")  # pending
            return _Proc(0, "Applying ...", "")

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        failed = ensure_self_db_migrated()

        assert failed is False
        migrate_calls = [c for c in calls if c[-2:] == ["db", "migrate"]]
        assert len(migrate_calls) == 1
        assert "migrations applied" in capsys.readouterr().out

    def test_ensure_skips_migrate_when_clean(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls: list[list[str]] = []

        def _run(cmd: list[str], **_kw: object) -> _Proc:
            calls.append(cmd)
            return _Proc(0, "", "")  # probe: nothing pending

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        failed = ensure_self_db_migrated()

        assert failed is False
        assert not [c for c in calls if c[-2:] == ["db", "migrate"]]
        assert "already migrated" in capsys.readouterr().out

    def test_ensure_quiet_emits_nothing_when_clean(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", lambda *a, **k: _Proc(0, "", ""))

        failed = ensure_self_db_migrated(quiet=True)

        assert failed is False
        assert capsys.readouterr().out == ""

    def test_ensure_quiet_still_reports_when_migrating(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _run(cmd: list[str], **_kw: object) -> _Proc:
            if "--check" in cmd:
                return _Proc(1, "", "")  # pending
            return _Proc(0, "Applying ...", "")

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        failed = ensure_self_db_migrated(quiet=True)

        assert failed is False
        assert "migrations applied" in capsys.readouterr().out

    def test_ensure_returns_failed_when_migration_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _run(cmd: list[str], **_kw: object) -> _Proc:
            if "--check" in cmd:
                return _Proc(1, "", "")  # pending
            return _Proc(1, "", "db locked")  # migrate fails

        monkeypatch.setattr(self_install_mod, "run_allowed_to_fail", _run)

        failed = ensure_self_db_migrated()

        assert failed is True
        assert "self-DB" in capsys.readouterr().out
