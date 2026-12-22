"""A checkout cut under an automatic branch sits in the same ticket directory as one cut under the plain branch."""

from pathlib import Path

import pytest

from teatree.config.branch_namespace import ticket_dir_for, worktree_dir_for
from teatree.core.worktree.worktree_collision import find_foreign_issue_worktrees

ISSUE = "102"
REPO = "example-product"


@pytest.mark.parametrize(
    ("branch", "directory"),
    [
        ("factory/102-feat-first-thing", "102-feat-first-thing"),
        ("102-feat-first-thing", "102-feat-first-thing"),
        ("factory/x-no-number", "factory/x-no-number"),
        ("factory/102", "factory/102"),
        ("feature/102-feat-x", "feature/102-feat-x"),
    ],
)
def test_the_ticket_directory_drops_the_automatic_prefix_only_in_front_of_an_issue_number(
    tmp_path: Path, branch: str, directory: str
) -> None:
    assert ticket_dir_for(tmp_path, branch) == tmp_path / directory


def _cut(workspace: Path, branch: str) -> Path:
    checkout = worktree_dir_for(workspace, branch, REPO)
    checkout.mkdir(parents=True)
    return checkout


class TestTicketDirForFactoryBranch:
    @pytest.mark.django_db
    @pytest.mark.parametrize("first_branch", ["102-fix-first-title", "factory/102-feat-first-title"])
    def test_a_second_checkout_of_the_issue_is_found_under_either_branch_name(
        self, tmp_path: Path, first_branch: str
    ) -> None:
        first = _cut(tmp_path, first_branch)
        own = ticket_dir_for(tmp_path, "factory/102-chore-second-title")

        found = find_foreign_issue_worktrees(ISSUE, own_path=own, workspace_dir=tmp_path)

        assert found == [first.parent.resolve()]

    @pytest.mark.django_db
    def test_a_checkout_under_the_automatic_branch_is_not_foreign_to_its_own_ticket(self, tmp_path: Path) -> None:
        own = ticket_dir_for(tmp_path, "factory/102-chore-second-title")
        _cut(tmp_path, "factory/102-chore-second-title")

        assert find_foreign_issue_worktrees(ISSUE, own_path=own, workspace_dir=tmp_path) == []
