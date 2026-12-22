"""The local lane passes the CI assigner's files to pytest and declares FULL only for a whole-suite selection."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci.assign_shards import ShardAssignment
from teatree.quality.affected_tests import Selection
from teatree.quality.durations_file import DURATIONS_PATH

_ROOT = Path(__file__).resolve().parents[2]
_DURATIONS = {"tests/test one.py": 8, "tests/test_b.py": 3, "tests/test_c.py": 1}


def _lane_result(
    root: Path, *arguments: str, selection: str, selector_exit: int = 0, corrupt: bool = False
) -> subprocess.CompletedProcess[str]:
    for source in ("dev/test-affected.sh", "dev/lib/xdist-workers.sh", "scripts/ci/assign_shards.py"):
        target = root / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_ROOT / source, target)
    (root / "tests").mkdir()
    for path in _DURATIONS:
        (root / path).touch()
    (root / DURATIONS_PATH).write_text(json.dumps({next(iter(_DURATIONS)): -1} if corrupt else _DURATIONS))
    stubs = {
        "t3": f'case " $* " in *" --pytest-args "*) printf "%s\\n" {shlex.quote(selection)}; exit {selector_exit};; esac',
        "uv": (
            'case "$*" in "run python scripts/ci/core_shards.py shards") echo 2;;\n'
            '  "run python "*) shift 2; exec "$SHARD_PYTHON" "$@";;\n'
            '  *pytest*) printf "%s\\0" "$@" >> calls; printf "\\n" >> calls;; *) exit 1;; esac'
        ),
    }
    for name, body in stubs.items():
        tool = root / name
        tool.write_text(f"#!/bin/sh\n{body}\n")
        tool.chmod(0o700)
    return subprocess.run(
        ["/bin/bash", "dev/test-affected.sh", *arguments],
        cwd=root,
        env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "SHARD_PYTHON": sys.executable},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("arguments", [[], ["--full"]])
@pytest.mark.parametrize("corrupt", [False, True])
def test_local_full_lane_uses_the_ci_assignment(tmp_path: Path, arguments: list[str], *, corrupt: bool) -> None:
    selection = " ".join(Selection(full=True, reason="changed selector").pytest_args())
    result = _lane_result(tmp_path, *arguments, selection=selection, corrupt=corrupt)
    calls = tmp_path / "calls"
    if corrupt:
        assert result.returncode == 2, result.stderr
        assert DURATIONS_PATH.as_posix() in result.stderr
        assert not calls.exists()
    else:
        assert result.returncode == 0, result.stderr
        groups = [line.rstrip("\0").split("\0") for line in calls.read_text().splitlines()]
        files = tuple(
            tuple(group[group.index("no:tach") + 1 : group.index("--teatree-selected-full")]) for group in groups
        )
        assert files == ShardAssignment.build(_DURATIONS, _DURATIONS, 2).groups


def test_a_scoped_selection_stays_under_the_whole_tree_guard(tmp_path: Path) -> None:
    result = _lane_result(tmp_path, selection="--tach --tach-base origin/main -p teatree.quality.force_keep_plugin")
    assert result.returncode == 0, result.stderr
    argv = (tmp_path / "calls").read_text().split("\0")
    assert "--tach" in argv
    assert "--teatree-selected-full" not in argv


@pytest.mark.parametrize(("selection", "selector_exit"), [("", 0), ("--tach", 7)])
def test_a_failed_or_empty_selector_refuses_to_run_pytest(tmp_path: Path, selection: str, selector_exit: int) -> None:
    result = _lane_result(tmp_path, selection=selection, selector_exit=selector_exit)
    assert result.returncode == 4
    assert "refusing to run pytest" in result.stderr
    assert not (tmp_path / "calls").exists()
