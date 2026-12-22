"""A ticket has one recorded branch per repository: a rename before shipping never adds a second one on the remote."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import Ticket, Worktree
from teatree.core.runners import ShipExecutor
from tests._branch_change import one_commit_branch
from tests._lifecycle_kit import sending_what_it_is_handed
from tests._stranded_fixtures import git
from tests.teatree_core.conftest import CommandOverlay

_RECORDED = "1519-ticket"
_RENAMED = "1519-fix-the-export"


class TestARenamedBranchShipsUnderItsRecordedName(TestCase):
    @pytest.fixture(autouse=True)
    def _checkout(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.repo = tmp_path / "repo"
        git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp_path)
        git("init", "-q", "-b", "main", str(self.repo), cwd=tmp_path)
        git("remote", "add", "origin", str(self.origin), cwd=self.repo)
        git("commit", "--allow-empty", "-q", "-m", "initial", cwd=self.repo)
        git("push", "-q", "origin", "main", cwd=self.repo)
        git("checkout", "-q", "-b", _RECORDED, cwd=self.repo)
        self._commit("first.txt")

    def _commit(self, name: str) -> str:
        (self.repo / name).write_text(f"{name}\n", encoding="utf-8")
        git("add", name, cwd=self.repo)
        git("commit", "-q", "-m", f"fix: {name}", cwd=self.repo)
        return git("rev-parse", "HEAD", cwd=self.repo)

    def _ticket(self) -> Ticket:
        ticket = Ticket.objects.create(
            overlay="test", issue_url="https://github.com/souliane/teatree/issues/1519", extra={"branch": _RECORDED}
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(self.repo),
            branch=_RECORDED,
            extra={"worktree_path": str(self.repo)},
        )
        return ticket

    def _ship(self, ticket: Ticket) -> tuple[bool, str]:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        host.create_pr.return_value = {"web_url": "https://github.com/souliane/teatree/pull/1520"}
        host.current_user.return_value = "souliane"
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}),
            patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=host),
            patch("teatree.core.runners.ship.branch_is_landed", return_value=False),
            patch("teatree.core.runners.ship.sha_conflicts_with_target", return_value=None),
            patch("teatree.core.management.commands._ship.gates.evaluate_ship_diff_gates", return_value=None),
            patch("teatree.core.runners.ship.push_branch", side_effect=sending_what_it_is_handed),
            one_commit_branch(("fix: the export", "")),
        ):
            result = ShipExecutor(ticket).run()
        return result.ok, result.detail

    def _remote_heads(self) -> set[str]:
        return set(git("for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=self.origin).split())

    def test_a_rename_of_a_published_branch_ships_under_the_published_name(self) -> None:
        git("push", "-q", "origin", _RECORDED, cwd=self.repo)
        git("branch", "-m", _RECORDED, _RENAMED, cwd=self.repo)
        head = self._commit("second.txt")
        ticket = self._ticket()

        ok, detail = self._ship(ticket)

        assert ok, detail
        assert self._remote_heads() == {"main", _RECORDED}
        assert git("rev-parse", f"refs/heads/{_RECORDED}", cwd=self.origin) == head
        assert ticket.worktrees.get().branch == _RECORDED
        assert git("branch", "--show-current", cwd=self.repo) == _RECORDED

    def test_a_published_name_holding_other_commits_ships_nothing(self) -> None:
        git("push", "-q", "origin", _RECORDED, cwd=self.repo)
        git("checkout", "-q", "-b", _RENAMED, "main", cwd=self.repo)
        self._commit("elsewhere.txt")
        ticket = self._ticket()

        ok, detail = self._ship(ticket)

        assert not ok
        assert _RECORDED in detail
        assert self._remote_heads() == {"main", _RECORDED}

    def test_a_rename_before_the_first_push_ships_under_the_new_name(self) -> None:
        git("branch", "-m", _RECORDED, _RENAMED, cwd=self.repo)
        ticket = self._ticket()

        ok, detail = self._ship(ticket)

        assert ok, detail
        assert self._remote_heads() == {"main", _RENAMED}
        assert ticket.worktrees.get().branch == _RENAMED
        assert Ticket.objects.get(pk=ticket.pk).extra["branch"] == _RENAMED
