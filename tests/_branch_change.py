"""A branch whose whole change is one commit: what a test of a merge request's text reads instead of a real branch."""

from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

from teatree.core.review.branch_change import BranchChange, BranchCommit

READ_CHANGE = "teatree.core.review.mr_text.read_branch_change"


def one_commit_change(message: tuple[str, str], *, branch: str = "feature") -> BranchChange:
    subject, body = message
    commits = (BranchCommit(subject, body),)
    return BranchChange(
        branch, "origin/main", base="0" * 40, head="1" * 40, tree="2" * 40, commits=commits, paths=("changed.py",)
    )


def one_commit_branch(message: tuple[str, str]) -> AbstractContextManager[MagicMock]:
    return patch(READ_CHANGE, return_value=one_commit_change(message))
