import os
import subprocess
from pathlib import Path

import pytest

from teatree.core.cleanup.unshipped_work import MAX_IGNORED_PATCH_BYTES, probe_unshipped_work


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in os.environ:
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }.items():
        monkeypatch.setenv(key, value)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))
    path = tmp_path / "checkout"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text("staticfiles/\n")
    (path / "tracked.txt").write_text("base\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "base")
    _git(path, "remote", "add", "origin", str(remote))
    _git(path, "push", "-q", "-u", "origin", "main")
    (path / "tracked.txt").write_text("committed fix\n")
    _git(path, "commit", "-q", "-am", "first fix")
    ignored = path / "staticfiles" / "large.bin"
    ignored.parent.mkdir()
    with ignored.open("wb") as stream:
        stream.truncate(MAX_IGNORED_PATCH_BYTES + 1)
    return path


def test_oversized_ignored_content_does_not_hide_the_unpushed_commit(checkout: Path) -> None:
    work = probe_unshipped_work(checkout)

    assert work.unreadable == ""
    assert work.unpushed_commits == [_git(checkout, "log", "-1", "--oneline")]
    assert "committed fix" in work.commits_patch
    assert work.ignored_paths == ["staticfiles/large.bin"]
    assert "staticfiles/large.bin" in work.dirty_paths
    assert work.uncommitted_patch == ""
    assert not work.remote_unverified


def test_tracked_and_nonignored_untracked_changes_are_still_captured(checkout: Path) -> None:
    (checkout / "tracked.txt").write_text("tracked edit\n")
    (checkout / "new.txt").write_text("untracked edit\n")

    work = probe_unshipped_work(checkout)

    assert work.unreadable == ""
    assert "tracked edit" in work.uncommitted_patch
    assert "untracked edit" in work.uncommitted_patch
    assert len(work.unpushed_commits) == 1


def test_a_missing_head_is_still_unreadable(checkout: Path) -> None:
    _git(checkout, "update-ref", "-d", "refs/heads/main")

    work = probe_unshipped_work(checkout)

    assert work.head_missing
    assert "no resolvable HEAD" in work.unreadable
