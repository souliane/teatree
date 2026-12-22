from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.models.shippable_work import (
    ShippableWork,
    shippable_work_of,
    worktree_bearings,
    worktree_carrying_the_change,
    worktree_holds_shippable_work,
)
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.utils import git as git_mod
from teatree.utils.run import CommandFailedError
from tests._git_repo import run_git
from tests.teatree_core.models._shared import _init_repo_with_branch


class TestWorktreeHoldsShippableWork(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _level_checkout(self) -> tuple[Path, Worktree]:
        repo = self._tmp_path / "repo"
        _init_repo_with_branch(repo, branch="feature", commits_ahead=0)
        row = Worktree.objects.create(
            ticket=Ticket.objects.create(), repo_path="repo", branch="feature", extra={"worktree_path": str(repo)}
        )
        return repo, row

    def test_a_staged_file_on_a_branch_level_with_its_base_is_work_to_ship(self) -> None:
        repo, row = self._level_checkout()
        (repo / "fix.py").write_text("fixed = True\n")
        run_git(repo, "add", "fix.py")

        assert worktree_holds_shippable_work(row) is True
        assert shippable_work_of(row) is ShippableWork.UNCOMMITTED

    def test_a_checkout_gone_from_disk_holds_nothing(self) -> None:
        row = Worktree(repo_path=str(self._tmp_path / "gone"), branch="feature")

        assert worktree_holds_shippable_work(row) is False

    def test_an_unreadable_status_raises_instead_of_reading_as_empty(self) -> None:
        _repo, row = self._level_checkout()
        failed = CommandFailedError(["git", "status"], 128, "", "fatal: index file corrupt")

        with (
            patch.object(git_mod, "has_tracked_changes", side_effect=failed),
            pytest.raises(WorktreeProbeUnverifiableError),
        ):
            worktree_holds_shippable_work(row)


class TestTheCheckoutCarryingTheChange(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _checkouts(self, *commits_ahead: int) -> list[Worktree]:
        ticket = Ticket.objects.create()
        rows = []
        for index, ahead in enumerate(commits_ahead):
            repo = self._tmp_path / f"ticket{ticket.pk}" / f"repo{index}"
            _init_repo_with_branch(repo, branch="feature", commits_ahead=ahead)
            rows.append(
                Worktree.objects.create(
                    ticket=ticket, repo_path=f"org/repo{index}", branch="feature", extra={"worktree_path": str(repo)}
                )
            )
        return rows

    def test_the_one_checkout_with_commits_ahead_is_the_carrier(self) -> None:
        empty, carrier = self._checkouts(0, 1)

        assert worktree_carrying_the_change(empty.ticket) == carrier

    def test_no_checkout_ahead_has_no_carrier(self) -> None:
        [row, _other] = self._checkouts(0, 0)

        assert worktree_carrying_the_change(row.ticket) is None

    def test_several_checkouts_ahead_have_no_single_carrier(self) -> None:
        [row, _other] = self._checkouts(1, 2)

        assert worktree_carrying_the_change(row.ticket) is None

    def test_a_row_naming_no_checkout_path_is_not_a_carrier(self) -> None:
        [row] = self._checkouts(0)
        Worktree.objects.create(ticket=row.ticket, repo_path="org/unprovisioned", branch="feature")

        assert worktree_carrying_the_change(row.ticket) is None

    def test_an_unreadable_checkout_leaves_no_carrier_beside_a_checkout_that_is_ahead_or_level(self) -> None:
        for neighbour_ahead in (1, 0):
            with self.subTest(neighbour_ahead=neighbour_ahead):
                [neighbour] = self._checkouts(neighbour_ahead)
                unreadable = Path(neighbour.worktree_path).parent / "unreadable"
                _init_repo_with_branch(unreadable, branch="other", commits_ahead=0)
                Worktree.objects.create(
                    ticket=neighbour.ticket,
                    repo_path="org/unreadable",
                    branch="feature",
                    extra={"worktree_path": str(unreadable)},
                )

                assert worktree_carrying_the_change(neighbour.ticket) is None


class TestAWorktreeRowNamesItsShipBearings(TestCase):
    def test_a_feature_branch_is_recorded_with_the_checkout_path(self) -> None:
        row = Worktree(repo_path="org/repo", branch="5076-fix-thing", extra={"worktree_path": "/ws/5076/repo"})

        assert worktree_bearings(row) == {
            "ship_invoking_path": "/ws/5076/repo",
            "ship_invoking_branch": "5076-fix-thing",
        }

    def test_a_default_or_missing_branch_leaves_only_the_path(self) -> None:
        for branch in ("main", "master", "HEAD", ""):
            with self.subTest(branch=branch):
                row = Worktree(repo_path="org/repo", branch=branch, extra={"worktree_path": "/ws/5076/repo"})

                assert worktree_bearings(row) == {"ship_invoking_path": "/ws/5076/repo"}
