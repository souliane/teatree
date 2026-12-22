"""The doctor reports the hook interpreter's measured ORM reachability."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hooks.scripts import django_bootstrap
from teatree.cli.doctor import checks_cold_hooks
from teatree.cli.doctor.checks_cold_hooks import _check_hook_orm_reachable
from teatree.hooks import orm_health
from tests._control_db_faults import ABSENT_DATABASE, url_of_an_absent_database
from tests._control_store import ControlStore
from tests._django_child_env import child_django_env


def test_absent_record_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(checks_cold_hooks, "_run_hook_probe", lambda *_args: None)

    assert _check_hook_orm_reachable() is False
    output = capsys.readouterr().out
    assert "WARN" in output
    assert "UNVERIFIED" in output


def test_recent_ok_record_cannot_replace_a_live_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(checks_cold_hooks, "_run_hook_probe", lambda *_args: None)
    orm_health.record_orm_health("ok", "working_control")

    assert _check_hook_orm_reachable() is False
    assert "UNVERIFIED" in capsys.readouterr().out


def test_unreachable_host_record_is_not_masked_by_container_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(checks_cold_hooks, "_run_hook_probe", lambda *_args: None)
    monkeypatch.setattr(orm_health, "hook_venue", lambda: "host")
    orm_health.record_orm_health("unreachable", "missing_control", "OperationalError")
    monkeypatch.setattr(orm_health, "hook_venue", lambda: "container")
    orm_health.record_orm_health("ok", "container_control")

    assert _check_hook_orm_reachable() is False
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "missing_control" in output
    assert orm_health.sys.executable in output


def test_missing_django_on_host_makes_container_doctor_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(orm_health, "hook_venue", lambda: "host")

    def missing_django() -> None:
        raise ModuleNotFoundError

    monkeypatch.setattr(django_bootstrap, "_django_setup", missing_django)
    monkeypatch.setattr(django_bootstrap, "_EMITTED_NOTES", set())
    assert django_bootstrap.bootstrap_teatree_django() is False

    monkeypatch.setattr(orm_health, "hook_venue", lambda: "container")
    monkeypatch.setattr(
        checks_cold_hooks,
        "_run_hook_probe",
        lambda *_args: {
            "status": "ok",
            "interpreter": "/container/python",
            "database": "container_control",
            "venue": "container",
        },
    )

    assert _check_hook_orm_reachable() is False
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "(host)" in output
    assert "ModuleNotFoundError" in output


def test_ok_record_passes_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(
        checks_cold_hooks,
        "_run_hook_probe",
        lambda *_args: {"status": "ok", "interpreter": "/hook/python", "database": "working_control"},
    )
    orm_health.record_orm_health("ok", "working_control")

    assert _check_hook_orm_reachable() is True
    assert capsys.readouterr().out == ""


def test_live_hook_interpreter_probe_failure_is_a_doctor_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(
        checks_cold_hooks,
        "_run_hook_probe",
        lambda *_args: {
            "status": "unreachable",
            "interpreter": "/hook/python",
            "database": "missing_db",
            "cause": "not open",
        },
    )

    assert _check_hook_orm_reachable() is False
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "/hook/python" in output
    assert "missing_db" in output


def test_live_hook_interpreter_probe_passes_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: tmp_path)
    monkeypatch.setattr(
        checks_cold_hooks,
        "_run_hook_probe",
        lambda *_args: {"status": "ok", "interpreter": "/hook/python", "database": "working_db"},
    )

    assert _check_hook_orm_reachable() is True
    assert capsys.readouterr().out == ""


class _SandboxedProbe:
    """The doctor's real ``_ORM_PROBE`` source, run under this interpreter against a private data dir."""

    def __init__(self, root: Path, control_db_url: str) -> None:
        self.state = root / "state"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "XDG_DATA_HOME": str(root / "xdg"),
            "T3_DATA_DIR": str(self.state),
            **child_django_env(control_db_url),
        }

    def aim_at(self, control_db_url: str) -> None:
        self.env.update(child_django_env(control_db_url))


@pytest.fixture
def real_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_store: ControlStore) -> _SandboxedProbe:
    sandbox = _SandboxedProbe(tmp_path, control_store.url)
    run_for_real = checks_cold_hooks.run_allowed_to_fail

    def run_under_this_interpreter(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        probe_source = argv[-1]
        return run_for_real([sys.executable, "-c", probe_source], **{**kwargs, "env": sandbox.env})

    monkeypatch.setattr(checks_cold_hooks, "run_allowed_to_fail", run_under_this_interpreter)
    monkeypatch.setattr(orm_health, "shared_hook_state_root", lambda: sandbox.state)
    return sandbox


def test_real_probe_fails_the_doctor_naming_interpreter_and_database_when_the_control_db_is_absent(
    real_probe: _SandboxedProbe, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
) -> None:
    real_probe.aim_at(url_of_an_absent_database(control_store))

    assert _check_hook_orm_reachable() is False

    output = capsys.readouterr().out
    assert "FAIL" in output
    assert sys.executable in output
    assert ABSENT_DATABASE in output


def test_real_probe_passes_silently_when_the_control_db_is_reachable(
    real_probe: _SandboxedProbe, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check_hook_orm_reachable() is True
    assert capsys.readouterr().out == ""
