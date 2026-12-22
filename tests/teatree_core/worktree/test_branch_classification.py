"""The git-only layers that prove a ref's commits are already on a target by patch."""

import os
import shutil
import subprocess
from pathlib import Path

from teatree.core.worktree.branch_classification import _content_redundancy, patch_landed_source

_GIT = shutil.which("git") or "/usr/bin/git"
_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_ENV
    ).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@example.test")
    _commit(tmp_path, "base.txt", "base\n")
    return tmp_path


def test_two_local_commits_the_other_head_holds_as_one_squash_are_a_synthetic_squash(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "local")
    _commit(repo, "a.txt", "a\n")
    _commit(repo, "b.txt", "b\n")
    _git(repo, "checkout", "-q", "-b", "forge", "main")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "a.txt", "b.txt")
    _git(repo, "commit", "-q", "-m", "squashed")

    assert patch_landed_source(str(repo), "local", "forge") == "synthetic-squash"


def test_commits_the_other_head_holds_one_by_one_are_cherry_zero(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "local")
    _commit(repo, "a.txt", "a\n")
    _git(repo, "checkout", "-q", "-b", "forge", "main")
    _commit(repo, "a.txt", "a\n")

    assert patch_landed_source(str(repo), "local", "forge") == "cherry-zero-unique"


def test_a_local_commit_the_other_head_lacks_decides_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "local")
    _commit(repo, "a.txt", "only here\n")
    _git(repo, "checkout", "-q", "-b", "forge", "main")
    _commit(repo, "a.txt", "something else\n")

    assert patch_landed_source(str(repo), "local", "forge") == ""


def test_an_unknown_head_decides_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    assert patch_landed_source(str(repo), "main", "no-such-ref") == ""


def test_the_verdict_the_reaper_reads_names_the_same_layer(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "local")
    _commit(repo, "a.txt", "a\n")
    _git(repo, "checkout", "-q", "-b", "forge", "main")
    _commit(repo, "a.txt", "a\n")

    verdict = _content_redundancy(str(repo), "local", "forge")

    assert verdict.redundant
    assert verdict.source == patch_landed_source(str(repo), "local", "forge")
