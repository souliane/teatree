"""A taken merge request's clone is used only at the head its origin holds now and the take recorded."""

from pathlib import Path
from unittest.mock import patch

from teatree.core.worktree.mr_source_checkout import SourceCheckout
from tests._git_repo import make_git_repo, run_git

_URL = "https://example.com/team/repo-a.git"


def _pushed(origin: Path, scratch: Path, message: str) -> str:
    run_git(scratch, "commit", "--allow-empty", "-m", message)
    run_git(scratch, "push", "-q", str(origin), "HEAD:refs/heads/feature")
    return run_git(scratch, "rev-parse", "HEAD")


def _clone_behind_its_origin(tmp_path: Path) -> tuple[Path, str, str]:
    origin = make_git_repo(tmp_path / "origin.git", bare=True)
    scratch = make_git_repo(tmp_path / "scratch")
    run_git(scratch, "push", "-q", str(origin), "HEAD:refs/heads/main")
    first = _pushed(origin, scratch, "first")
    clone = tmp_path / "clones" / "repo-a"
    clone.parent.mkdir()
    run_git(tmp_path, "clone", "-q", str(origin), str(clone))
    return clone, first, _pushed(origin, scratch, "second")


def test_the_clone_is_used_at_the_head_its_origin_holds_now(tmp_path: Path) -> None:
    clone, _first, pushed = _clone_behind_its_origin(tmp_path)

    with patch("teatree.utils.git.remote_url", return_value=_URL):
        assert SourceCheckout("team/repo-a", "feature", pushed, _URL).clone_at_head(tmp_path / "clones") == clone


def test_a_clone_whose_origin_moved_past_the_taken_head_is_not_used(tmp_path: Path) -> None:
    _clone, first, _pushed_head = _clone_behind_its_origin(tmp_path)

    with patch("teatree.utils.git.remote_url", return_value=_URL):
        assert SourceCheckout("team/repo-a", "feature", first, _URL).clone_at_head(tmp_path / "clones") is None
