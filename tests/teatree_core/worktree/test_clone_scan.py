from pathlib import Path

from teatree.core.worktree.clone_scan import clone_holding_commit, find_clone_path, unambiguous_clone_path
from tests._git_repo import make_git_repo, run_git


def test_the_unambiguous_resolution_refuses_two_same_basename_clones(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    make_git_repo(workspace / "a" / "tool")
    make_git_repo(workspace / "b" / "tool")

    assert find_clone_path(workspace, "tool") == workspace / "a" / "tool"
    assert unambiguous_clone_path(workspace, "tool") is None


def test_the_unambiguous_resolution_answers_a_single_match(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    make_git_repo(workspace / "a" / "tool")

    assert unambiguous_clone_path(workspace, "tool") == workspace / "a" / "tool"


class TestCloneHoldingCommit:
    def test_the_one_clone_holding_the_commit_is_found(self, tmp_path: Path) -> None:
        holder = make_git_repo(tmp_path / "project")
        (holder / "only-here.txt").write_text("x")
        run_git(holder, "add", "only-here.txt")
        run_git(holder, "commit", "-q", "-m", "only in the holder")
        make_git_repo(tmp_path / "other")
        (tmp_path / "loose-file").write_text("x")
        assert clone_holding_commit(tmp_path, run_git(holder, "rev-parse", "HEAD")) == holder

    def test_two_clones_holding_it_answer_none(self, tmp_path: Path) -> None:
        holder = make_git_repo(tmp_path / "project")
        sha = run_git(holder, "rev-parse", "HEAD")
        run_git(tmp_path, "clone", "-q", str(holder), str(tmp_path / "copy"))
        assert clone_holding_commit(tmp_path, sha) is None

    def test_a_missing_workspace_answers_none(self, tmp_path: Path) -> None:
        assert clone_holding_commit(tmp_path / "absent", "a" * 40) is None
