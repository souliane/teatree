"""A real git repository pair for the branch-update tests: ``origin`` (bare), a clone on a factory branch."""

from pathlib import Path

import pytest

from teatree.utils.git import run_strict

BRANCH = "factory/feature"


def git(repo: Path, *args: str) -> str:
    return run_strict(repo=str(repo), args=list(args))


def commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"edit {name}")


def make_repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", str(origin), str(work))
    git(work, "checkout", "-b", "main")
    commit(work, "shared.txt", "one\n")
    git(work, "push", "-u", "origin", "main")
    git(work, "checkout", "-b", BRANCH)
    commit(work, "feature.txt", "feature\n")
    git(work, "push", "-u", "origin", BRANCH)
    return origin, work


def main_moves(origin: Path, name: str, text: str) -> None:
    other = origin.parent / f"other-{name}"
    git(origin.parent, "clone", str(origin), str(other))
    commit(other, name, text)
    git(other, "push", "origin", "main")
