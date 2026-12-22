from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.intake.ticket_checkout import check_out_named_repos
from teatree.core.models import Ticket, Worktree
from teatree.utils import git
from tests.teatree_core.conftest import CommandOverlay

_NUMBER = "3234"
_PUBLISHED = f"{_NUMBER}-fix-the-export"


class TestATicketWithNoRecordedBranchTakesTheOneRemoteBranchCarryingItsNumber(TestCase):
    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.workspace = tmp_path / "home" / "workspace" / "t3-workspaces"
        self.enterContext(patch.object(Path, "home", return_value=tmp_path / "home"))
        self.workspace.mkdir(parents=True)
        self.origin = tmp_path / "origin" / "repo-a.git"
        git.run_strict(repo=str(tmp_path), args=["init", "-q", "--bare", "-b", "main", str(self.origin)])
        self.clone = self.workspace / "repo-a"
        self.clone.mkdir(parents=True)
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.email", "t@example.com"],
            ["config", "user.name", "t"],
            ["remote", "add", "origin", str(self.origin)],
        ):
            git.run_strict(repo=str(self.clone), args=args)
        self._commit("README.md")
        git.run_strict(repo=str(self.clone), args=["push", "-q", "-u", "origin", "main"])

    def _commit(self, name: str) -> str:
        (self.clone / name).write_text(name, encoding="utf-8")
        git.run_strict(repo=str(self.clone), args=["add", "-A"])
        git.run_strict(repo=str(self.clone), args=["commit", "-q", "-m", f"add {name}"])
        return git.run_strict(repo=str(self.clone), args=["rev-parse", "HEAD"])

    def _publish(self, branch: str) -> str:
        git.run_strict(repo=str(self.clone), args=["checkout", "-q", "-b", branch, "main"])
        tip = self._commit(f"{branch.replace('/', '-')}.txt")
        git.run_strict(repo=str(self.clone), args=["push", "-q", "origin", branch])
        git.run_strict(repo=str(self.clone), args=["checkout", "-q", "main"])
        git.run_strict(repo=str(self.clone), args=["branch", "-q", "-D", branch])
        return tip

    def _check_out(self) -> Ticket:
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url=f"https://example.com/acme/repo-a/-/issues/{_NUMBER}",
            repos=["repo-a"],
            extra={"description": "export the widget files"},
        )
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}),
            patch("teatree.core.runners.provision.clone_root", return_value=self.workspace),
            patch("teatree.core.intake.ticket_branch.clone_root", return_value=self.workspace),
            patch("teatree.core.runners.provision.worktree_root", return_value=self.workspace),
            patch("teatree.core.worktree.venue_safe_registry.canonical_worktree_root", return_value=self.workspace),
        ):
            result = check_out_named_repos(ticket)
        assert result.ok, result.detail
        ticket.refresh_from_db()
        return ticket

    def _checked_out_head(self, ticket: Ticket) -> str:
        return git.run_strict(repo=Worktree.objects.get(ticket=ticket).worktree_path, args=["rev-parse", "HEAD"])

    def test_the_one_published_branch_is_recorded_and_checked_out_at_its_remote_tip(self) -> None:
        tip = self._publish(_PUBLISHED)
        self._publish(f"{_NUMBER}0-another-issue")

        ticket = self._check_out()

        assert ticket.extra["branch"] == _PUBLISHED
        assert Worktree.objects.get(ticket=ticket).branch == _PUBLISHED
        assert self._checked_out_head(ticket) == tip

    def test_two_published_branches_carrying_the_number_leave_a_new_branch(self) -> None:
        self._publish(_PUBLISHED)
        self._publish(f"feature/{_NUMBER}-second-try")

        ticket = self._check_out()

        assert ticket.extra["branch"] not in {_PUBLISHED, f"feature/{_NUMBER}-second-try"}
        assert ticket.extra["branch"].startswith(f"{_NUMBER}-")
