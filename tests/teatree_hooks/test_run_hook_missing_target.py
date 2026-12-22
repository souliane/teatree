"""A hook whose script vanished under a live session is named once and never breaks the session.

An update replaces the installed plugin copy while Claude Code still holds the old hook commands. The launcher is the
one fixed path every command goes through, so it is where a missing script becomes a notice and a health row instead
of a Python "can't open file" failure on every tool call.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_INSTALLED_FILES = ("run-hook.sh", "hook_router.py")


def _installed_copy(root: Path) -> Path:
    scripts = root / "plugin" / "hooks" / "scripts"
    scripts.mkdir(parents=True)
    for name in _INSTALLED_FILES:
        shutil.copy(_REPO_ROOT / "hooks" / "scripts" / name, scripts / name)
    return scripts


_FORKING_LAUNCH = '"$@"; exit $?'


def _run(
    scripts: Path, data_dir: Path, event: str, *, session: str | None = "session-1"
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(data_dir), "T3_DATA_DIR": str(data_dir)}
    if session is not None:
        env["CLAUDE_CODE_SESSION_ID"] = session
    bash = shutil.which("bash") or "bash"
    return subprocess.run(
        [
            bash,
            "-c",
            _FORKING_LAUNCH,
            "launcher",
            bash,
            str(scripts / "run-hook.sh"),
            str(scripts / "gone.py"),
            "--event",
            event,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=30,
    )


def _rows(data_dir: Path) -> list[dict[str, str]]:
    health = data_dir / "hook-health.jsonl"
    return [json.loads(line) for line in health.read_text(encoding="utf-8").splitlines()] if health.exists() else []


def test_a_deleted_script_exits_zero_names_the_command_and_asks_for_a_restart(tmp_path: Path) -> None:
    scripts = _installed_copy(tmp_path)

    proc = _run(scripts, tmp_path / "data", "PreToolUse")

    assert proc.returncode == 0
    assert str(scripts / "gone.py") in proc.stderr
    assert "restart" in proc.stderr.lower()
    assert "not found" in proc.stderr.lower() or "missing" in proc.stderr.lower()


def test_it_appends_one_health_row_and_names_the_hook_once_per_session(tmp_path: Path) -> None:
    scripts = _installed_copy(tmp_path)
    data_dir = tmp_path / "data"

    first = _run(scripts, data_dir, "PreToolUse")
    second = _run(scripts, data_dir, "PreToolUse")
    other_session = _run(scripts, data_dir, "PreToolUse", session="session-2")

    assert first.stderr
    assert not second.stderr
    assert other_session.stderr
    rows = _rows(data_dir)
    assert len(rows) == 2
    assert set(rows[0]) == {"ts", "event", "command", "reason"}
    assert rows[0]["event"] == "PreToolUse"
    assert str(scripts / "gone.py") in rows[0]["command"]


def test_a_launch_without_a_session_id_is_named_once_however_many_processes_start_it(tmp_path: Path) -> None:
    scripts = _installed_copy(tmp_path)
    data_dir = tmp_path / "data"

    first = _run(scripts, data_dir, "PreToolUse", session=None)
    second = _run(scripts, data_dir, "PreToolUse", session=None)

    assert (first.returncode, second.returncode) == (0, 0)
    assert first.stderr
    assert not second.stderr
    assert len(_rows(data_dir)) == 1


def test_a_task_created_hook_stays_silent_on_stderr_but_still_leaves_its_row(tmp_path: Path) -> None:
    scripts = _installed_copy(tmp_path)

    proc = _run(scripts, tmp_path / "data", "TaskCreated")

    assert (proc.returncode, proc.stderr) == (0, "")
    assert [row["event"] for row in _rows(tmp_path / "data")] == ["TaskCreated"]


def test_a_script_that_is_still_there_runs_untouched(tmp_path: Path) -> None:
    scripts = _installed_copy(tmp_path)
    (scripts / "gone.py").write_text("print('ran')\n", encoding="utf-8")

    proc = _run(scripts, tmp_path / "data", "PreToolUse")

    assert (proc.returncode, proc.stdout.strip(), proc.stderr) == (0, "ran", "")
    assert _rows(tmp_path / "data") == []
