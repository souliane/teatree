"""A remote tip is what the remote lists now, fetched here when missing, whatever the local refs say."""

import subprocess
from pathlib import Path

import pytest

from teatree.utils.default_tip import RemoteTip, remote_default_branch, remote_tip
from teatree.utils.git_run import replace_free_runner

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *IDENTITY, *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _commit(cwd: Path, message: str) -> str:
    _git(cwd, "commit", "-q", "--allow-empty", "-m", message)
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "remote.git")], check=True)
    _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), "clone")
    work = tmp_path / "clone"
    _commit(work, "first")
    _git(work, "push", "-q", "origin", "main")
    return work


def _moved_by_someone_else(clone: Path) -> str:
    other = clone.parent / "other"
    _git(clone.parent, "clone", "-q", str(clone.parent / "remote.git"), "other")
    moved = _commit(other, "the default branch moves on")
    _git(other, "push", "-q", "origin", "main")
    return moved


def test_the_tip_the_remote_lists_and_this_clone_holds_is_usable(clone: Path) -> None:
    tip = remote_tip(replace_free_runner(clone), "origin")

    assert tip == RemoteTip(_git(clone, "rev-parse", "main"), held=True)
    assert tip.usable == tip.sha


def test_a_tip_the_remote_moved_to_is_fetched_into_this_clone(clone: Path) -> None:
    moved = _moved_by_someone_else(clone)

    tip = remote_tip(replace_free_runner(clone), "origin")

    assert tip.usable == moved
    assert _git(clone, "cat-file", "-t", moved) == "commit"


def test_a_local_tracking_ref_moved_by_the_checkout_changes_nothing(clone: Path) -> None:
    listed = _git(clone, "rev-parse", "main")
    _git(clone, "update-ref", "refs/remotes/origin/main", _commit(clone, "a local commit the remote never saw"))
    _git(clone, "remote", "set-head", "origin", "main")

    assert remote_tip(replace_free_runner(clone), "origin").usable == listed


def test_a_remote_that_cannot_be_listed_has_no_tip_and_says_its_listing_failed(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    _git(tmp_path, "remote", "add", "origin", str(tmp_path / "missing.git"))

    tip = remote_tip(replace_free_runner(tmp_path), "origin")

    assert tip == RemoteTip(listing_failed=True)
    assert not tip.usable


def test_an_empty_remote_lists_no_tip_and_its_listing_did_not_fail(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "empty.git")], check=True)
    _git(tmp_path, "clone", "-q", str(tmp_path / "empty.git"), "fresh")

    tip = remote_tip(replace_free_runner(tmp_path / "fresh"), "origin")

    assert tip == RemoteTip()
    assert not tip.listing_failed


def test_a_listed_tip_no_fetch_can_bring_here_is_not_usable() -> None:
    answers = {"ls-remote": (0, f"{'a' * 40}\tHEAD\n"), "cat-file": (1, ""), "fetch": (128, "")}

    tip = remote_tip(lambda *argv: answers[argv[0]], "origin")

    assert tip == RemoteTip("a" * 40, held=False)
    assert not tip.usable
    assert tip.base_of(lambda *argv: (0, "b" * 40), "HEAD") == ""


def test_a_named_branch_is_read_as_the_remote_lists_it_not_its_default(clone: Path) -> None:
    _git(clone, "checkout", "-q", "-b", "release")
    release = _commit(clone, "cut the release")
    _git(clone, "push", "-q", "origin", "release")
    _git(clone, "checkout", "-q", "main")
    _git(clone, "update-ref", "refs/remotes/origin/release", _git(clone, "rev-parse", "main"))

    assert remote_tip(replace_free_runner(clone), "origin", "release").usable == release


def test_a_head_is_based_on_a_held_tip_where_their_histories_meet(clone: Path) -> None:
    base = _git(clone, "rev-parse", "main")
    _git(clone, "checkout", "-q", "-b", "feature")
    _commit(clone, "own work")
    moved = _moved_by_someone_else(clone)
    run = replace_free_runner(clone)

    tip = remote_tip(run, "origin")

    assert tip.usable == moved
    assert tip.base_of(run, "feature") == base


def test_no_base_is_read_for_histories_that_never_meet(clone: Path) -> None:
    _git(clone, "checkout", "-q", "--orphan", "unrelated")
    _commit(clone, "a history of its own")
    run = replace_free_runner(clone)

    assert remote_tip(run, "origin").base_of(run, "unrelated") == ""


class TestTheDefaultBranchTheRemoteLists:
    def test_it_is_the_branch_the_remotes_head_names(self, clone: Path) -> None:
        _git(clone.parent / "remote.git", "symbolic-ref", "HEAD", "refs/heads/main")

        assert remote_default_branch(replace_free_runner(str(clone)), "origin") == "refs/heads/main"

    def test_a_remote_that_lists_no_head_names_none(self, tmp_path: Path) -> None:
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "empty.git")], check=True)
        _git(tmp_path, "clone", "-q", str(tmp_path / "empty.git"), "fresh")

        assert remote_default_branch(replace_free_runner(str(tmp_path / "fresh")), "origin") == ""

    def test_a_remote_that_cannot_be_listed_is_unread_never_empty(self, clone: Path) -> None:
        _git(clone, "remote", "set-url", "origin", str(clone.parent / "absent.git"))

        assert remote_default_branch(replace_free_runner(str(clone)), "origin") is None
