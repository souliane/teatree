# test-path: cross-cutting — drives hook_router.py (hooks/) as a subprocess; no src/teatree/ mirror.
"""SUBPROCESS-level liveness: the unknown-repo push gate fires in the real hook process.

This drives the real ``hook_router.main()`` in a subprocess (the exact ``--event PreToolUse`` harness
shape) so no Django registry exists, exactly as the live hook runs. With a stored scope, a push to a
repository outside it must DENY (exit 2) even with a stored ``false`` switch row, and a push inside it
must never be refused by this gate.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._control_store import ControlStore
from tests._test_home import home_under

HOOK_ROUTER = Path(__file__).resolve().parent.parent / "hooks" / "scripts" / "hook_router.py"
_REPO_ROOT = HOOK_ROUTER.parent.parent.parent

# A stored ``false`` row for the retired switch, and the unrelated foreign-branch gate off so it does not deny
# the ``git push`` first and mask the gate under test.
_STORED_ROWS: dict[str, object] = {
    "unknown_repo_push_gate_enabled": False,
    "foreign_branch_push_gate_enabled": False,
    "overlays": {
        "t3-teatree": {"owned_repos": {"gitlab.com": ["example-group"]}, "require_owned_repo_approval": True},
    },
}


_DRIVER = """
import io, sys, json
import hooks.scripts.hook_router as r
sys.argv = ["hook_router.py", "--event", "PreToolUse"]
sys.stdin = io.StringIO(json.dumps({payload}))
r.main()
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )


def _repo_with_remote(path: Path, remote_url: str) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "remote", "add", "origin", remote_url)
    return path


@pytest.fixture
def home_with_stored_rows(tmp_path: Path, control_store: ControlStore) -> Path:
    control_store.set_settings(_STORED_ROWS)
    return home_under(tmp_path)


def _drive_push(
    repo: Path, home: Path, command: str = "git push origin HEAD", cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd if cwd is not None else repo),
        "session_id": "subproc-scope-live",
    }
    code = _DRIVER.format(payload=json.dumps(payload))
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env={
            **os.environ,
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), str(_REPO_ROOT / "tests")]),
            "XDG_DATA_HOME": str(home / "xdg"),
        },
    )


def test_unknown_repo_push_denies_in_the_real_subprocess(tmp_path: Path, home_with_stored_rows: Path) -> None:
    repo = _repo_with_remote(tmp_path / "unk", "git@gitlab.com:acme/tool.git")
    result = _drive_push(repo, home_with_stored_rows)
    assert result.returncode == 2, (
        "the unknown-repo gate must DENY in the un-bootstrapped hook subprocess; "
        f"got exit {result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}"
    )
    decision = json.loads(result.stdout)
    assert decision["permissionDecision"] == "deny"
    assert "have the new repository allowed" in decision["permissionDecisionReason"]


def test_a_github_push_denies_in_the_real_subprocess(tmp_path: Path, home_with_stored_rows: Path) -> None:
    repo = _repo_with_remote(tmp_path / "gh", "git@github.com:a/b.git")
    assert _drive_push(repo, home_with_stored_rows).returncode == 2


def test_dash_c_push_denies_in_the_real_subprocess(tmp_path: Path, home_with_stored_rows: Path) -> None:
    """The landing-dir resolver must reach the un-bootstrapped subprocess too.

    ``git -C <outside> push`` from an in-scope session cwd: the target repo decides,
    and resolving it imports ``teatree.hooks._commit_repo_dir`` in a process where
    ``teatree`` is only importable via the gate's own src-path insert.
    """
    outside = _repo_with_remote(tmp_path / "dashc-out", "git@gitlab.com:acme/tool.git")
    session = _repo_with_remote(tmp_path / "dashc-factory", "git@gitlab.com:example-group/example-product.git")
    result = _drive_push(outside, home_with_stored_rows, command=f"git -C {outside} push origin main", cwd=session)
    assert result.returncode == 2, (
        "a `git -C <outside-repo> push` must DENY on the TARGET repo, not the session cwd; "
        f"got exit {result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}"
    )


def test_factory_repo_push_is_never_refused_by_this_gate(tmp_path: Path, home_with_stored_rows: Path) -> None:
    repo = _repo_with_remote(tmp_path / "example", "git@gitlab.com:example-group/tooling/example-factory.git")
    result = _drive_push(repo, home_with_stored_rows)
    assert result.returncode == 0, (
        f"a push to a product repository must not deny; got exit {result.returncode}, stderr={result.stderr!r}"
    )
