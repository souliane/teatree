import shutil
import subprocess
from pathlib import Path

from teatree.utils.git_run import replace_free_runner

_GIT = shutil.which("git") or "/usr/bin/git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run([_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_a_replaced_commit_reads_as_itself_and_a_failure_keeps_its_code(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    for message in ("real", "stand-in"):
        _git(
            tmp_path,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            message,
        )
    real, stand_in = _git(tmp_path, "rev-parse", "HEAD~1"), _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "replace", real, stand_in)
    run = replace_free_runner(tmp_path)

    assert _git(tmp_path, "log", "-1", "--format=%s", real) == "stand-in"
    assert run("log", "-1", "--format=%s", real) == (0, "real\n")
    assert run("rev-parse", "--verify", "-q", "refs/heads/absent")[0] != 0
