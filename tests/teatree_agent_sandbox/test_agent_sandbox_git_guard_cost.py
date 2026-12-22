"""What one guarded `git` costs a privileged role before the real git starts: modules loaded and git processes spawned."""

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from teatree.agent_sandbox import git_guard
from teatree.agent_sandbox.git_guard_deployment import GuardDeployment
from tests._cleanup_proof_kit import install_recording_git

SRC = Path(__file__).resolve().parents[2] / "src"
REAL_GIT = shutil.which("git") or "/usr/bin/git"
HEAVY_MODULES = ("dataclasses", "inspect", "ipaddress", "shutil", "subprocess", "urllib.parse")
MOST_GIT_PROCESSES_FOR_A_PLAIN_COMMAND = 6
PROBE = """
import json, sys
from teatree.agent_sandbox import git_guard
git_guard._replace_process = lambda command, env: 0
code = git_guard.main(json.loads(sys.argv[1]))
print(json.dumps({"exit": code, "loaded": sorted(name for name in json.loads(sys.argv[2]) if name in sys.modules)}))
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    subprocess.run([REAL_GIT, "init", "-q", "-b", "main", str(path)], check=True)
    return path


def _guarded_run(repo: Path, tmp_path: Path, *git_arguments: str) -> dict[str, object]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(SRC),
        "GIT_CONFIG_GLOBAL": str(tmp_path / ".gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    done = subprocess.run(
        [sys.executable, "-P", "-S", "-c", PROBE, json.dumps(git_arguments), json.dumps(HEAVY_MODULES)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


def test_a_plain_command_runs_without_loading_the_heavy_standard_library(repo: Path, tmp_path: Path) -> None:
    assert _guarded_run(repo, tmp_path, "rev-parse", "--git-dir") == {"exit": 0, "loaded": []}


def test_a_push_loads_the_rules_that_vet_it(repo: Path, tmp_path: Path) -> None:
    assert "ipaddress" in _guarded_run(repo, tmp_path, "push", "origin", "main")["loaded"]


def test_a_plain_command_costs_a_bounded_number_of_git_processes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_calls = install_recording_git(tmp_path, monkeypatch)
    monkeypatch.chdir(repo)
    recorder = tmp_path / "recording-git" / "git"
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}

    git_guard.guarded_command(
        ["rev-parse", "--git-dir"], env, deployment=GuardDeployment(home=tmp_path, real_git=str(recorder))
    )

    processes = git_calls()
    assert len(processes) <= MOST_GIT_PROCESSES_FOR_A_PLAIN_COMMAND
    assert sum("alias.rev-parse" in process for process in processes) == 1


@pytest.mark.parametrize(
    "stuck_push",
    ["exec sleep 60", "exec 1>&-; exec sleep 60", "exec yes"],
    ids=["output-open", "output-closed", "output-never-stops"],
)
def test_a_push_dry_run_that_outlives_its_deadline_is_stopped_and_the_push_refused(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stuck_push: str
) -> None:
    stuck = tmp_path / "stuck-git"
    stuck.write_text(
        f'#!/bin/sh\ncase " $* " in *" push "*) {stuck_push};; esac\nexec {REAL_GIT} "$@"\n', encoding="utf-8"
    )
    stuck.chmod(stuck.stat().st_mode | stat.S_IXUSR)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(git_guard, "PUSH_VET_SECONDS", 0.5)
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    started = time.monotonic()

    with pytest.raises(git_guard.GuardRefusalError, match="dry run reported no URL"):
        git_guard.guarded_command(
            ["push", "origin", "main"], env, deployment=GuardDeployment(home=tmp_path, real_git=str(stuck))
        )

    assert time.monotonic() - started < 30


def test_a_repository_config_larger_than_a_pipe_buffer_is_read_to_its_last_key(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inert_remotes = "".join(f'[remote "r{number}"]\n\turl = https://example.test/r{number}\n' for number in range(3000))
    with (repo / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(f"{inert_remotes}[alias]\n\tlast = status\n")
    monkeypatch.chdir(repo)
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}

    with pytest.raises(git_guard.GuardRefusalError, match=r"alias\.last"):
        git_guard.guarded_command(
            ["rev-parse", "--git-dir"], env, deployment=GuardDeployment(home=tmp_path, real_git=REAL_GIT)
        )
