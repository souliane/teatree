"""A branch no ticket owns is put on its own ticket from its checkout, so a self-review can be queued on it."""

import tempfile
from pathlib import Path

from django.test import TestCase

from teatree.core.management.commands._ensure_pr_self_review import adopt_ticketless_branch
from teatree.core.models import Ticket, Worktree
from tests._git_repo import make_git_repo, run_git

BRANCH = "feat-q"


class TestABranchNoTicketOwnsLandsOnItsOwnTicket(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.clone = make_git_repo(root / "teatree")
        self.checkout = root / "wt"
        run_git(self.clone, "worktree", "add", "-q", "-b", BRANCH, str(self.checkout))

    def test_a_linked_checkout_on_the_branch_is_recorded_on_its_own_ticket(self) -> None:
        ticket = adopt_ticketless_branch(str(self.checkout), BRANCH)

        assert ticket is not None
        assert ticket.issue_url == f"auto:{BRANCH}"
        row = Worktree.objects.get(ticket=ticket)
        assert (row.branch, row.repo_path) == (BRANCH, "teatree")
        assert row.extra["worktree_path"] == str(self.checkout)

    def test_a_main_clone_is_left_alone(self) -> None:
        run_git(self.clone, "checkout", "-q", "-b", "feat-main-clone")

        assert adopt_ticketless_branch(str(self.clone), "feat-main-clone") is None
        assert not Ticket.objects.exists()

    def test_a_checkout_standing_on_another_branch_is_left_alone(self) -> None:
        assert adopt_ticketless_branch(str(self.checkout), "feat-other") is None
        assert not Ticket.objects.exists()
