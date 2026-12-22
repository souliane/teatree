"""The ship executor pushes the commit its checks judged, never one that landed while they ran."""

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

_BRANCH = "1519-fix-pinned-push"


@pytest.mark.usefixtures("passed_change_checks")
class TestTheShipPushesTheCheckedCommit(TestCase):
    @pytest.fixture(autouse=True)
    def _checkout(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.repo = tmp_path / "repo"
        git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp_path)
        git("init", "-q", "-b", "main", str(self.repo), cwd=tmp_path)
        for key, value in (("user.email", "t@example.test"), ("user.name", "t")):
            git("config", key, value, cwd=self.repo)
        git("remote", "add", "origin", str(self.origin), cwd=self.repo)
        git("commit", "--allow-empty", "-q", "-m", "initial", cwd=self.repo)
        git("checkout", "-q", "-b", _BRANCH, cwd=self.repo)
        (self.repo / "fix.txt").write_text("the reviewed change\n", encoding="utf-8")
        git("add", "fix.txt", cwd=self.repo)
        git("commit", "-q", "-m", "fix: the reviewed change", cwd=self.repo)
        self.checked = git("rev-parse", "HEAD", cwd=self.repo)

    def _ticket(self) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/1519")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(self.repo),
            branch=_BRANCH,
            extra={"worktree_path": str(self.repo)},
        )
        return ticket

    def _commit_during_the_checks(self, *_args: object) -> None:
        (self.repo / "late.txt").write_text("landed while the checks ran\n", encoding="utf-8")
        git("add", "late.txt", cwd=self.repo)
        git("commit", "-q", "-m", "a commit no check saw", cwd=self.repo)

    def test_a_commit_landing_during_the_checks_never_reaches_the_remote(self) -> None:
        host = MagicMock()
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        host.create_pr.return_value = {"web_url": "https://github.com/souliane/teatree/pull/1520"}
        host.current_user.return_value = "souliane"

        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": CommandOverlay()}),
            patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=host),
            patch("teatree.core.runners.ship.branch_is_landed", return_value=False),
            patch("teatree.core.runners.ship.sha_conflicts_with_target", return_value=None),
            patch(
                "teatree.core.management.commands._ship.gates.evaluate_ship_diff_gates",
                side_effect=self._commit_during_the_checks,
            ),
            patch("teatree.core.runners.ship.push_branch", side_effect=sending_what_it_is_handed),
            one_commit_branch(("fix: the reviewed change", "")),
        ):
            result = ShipExecutor(self._ticket()).run()

        assert result.ok, result.detail
        assert git("rev-parse", "HEAD", cwd=self.repo) != self.checked
        assert git("rev-parse", f"refs/heads/{_BRANCH}", cwd=self.origin) == self.checked
