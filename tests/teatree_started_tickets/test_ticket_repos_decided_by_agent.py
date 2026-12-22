"""A ticket works on the repositories its agent decided, whatever project its issue is filed in."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.models import Ticket
from teatree.loop.shipping_hold_settle import settle_held_tickets
from teatree.started_tickets.sweep import sweep
from tests._shipping_kit import Checkouts, SettleCase, forge

BUG = "https://gitlab.com/example-group/tracker/-/issues/{}"
PRODUCT = "example-group/example-product"
PRODUCT_ISSUE = f"https://gitlab.com/{PRODUCT}/-/issues/{{}}"


class TestATicketFiledInTheBugsTracker(SettleCase):
    def setUp(self) -> None:
        super().setUp()
        self.product = Checkouts(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(), slug=PRODUCT)
        for module in ("teatree.started_tickets.workspace", "teatree.core.worktree.ticket_checkouts"):
            self.enterContext(patch(f"{module}.worktree_root", return_value=self.product.root))

    def _work(self, number: int) -> Path:
        return self.product.cut(f"{number}-the-fix", f"{number}-the-fix", ahead=True, repo="example-product")

    def test_its_checkout_of_the_code_repository_becomes_its_row_and_names_the_repository(self) -> None:
        ticket = self.live(2707, url=BUG.format(2707))
        path = self._work(2707)

        with forge():
            sweep()

        row = ticket.worktrees.get()
        assert (row.repo_path, row.worktree_path) == ("example-product", str(path))
        assert Ticket.objects.get(pk=ticket.pk).repos == ["example-product"]

    def test_held_after_its_review_it_is_released_to_shipping_and_never_retired(self) -> None:
        ticket = self.held(2708, url=BUG.format(2708))
        self._work(2708)

        with forge():
            sweep()
            [result] = settle_held_tickets()

        ticket.refresh_from_db()
        assert result.action == "release"
        assert ticket.state != Ticket.State.IGNORED
        assert ticket.tasks.filter(phase="shipping").exists()

    def test_with_no_row_its_held_review_is_kept_for_the_work_in_the_code_repository(self) -> None:
        ticket = self.held(2711, url=BUG.format(2711))
        path = self._work(2711)

        with forge():
            [result] = settle_held_tickets()

        ticket.refresh_from_db()
        assert (result.action, result.reason) == ("hold", f"checkout {path}")
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_ticket_of_the_code_repository_with_the_same_number_keeps_its_own_checkout(self) -> None:
        bug = self.live(2709, url=BUG.format(2709))
        owner = self.live(2709, url=PRODUCT_ISSUE.format(2709))
        record_ticket_repos(owner, ["example-product"])
        self._work(2709)

        with forge():
            sweep()

        assert not bug.worktrees.exists()
        assert owner.worktrees.get().repo_path == "example-product"

    def test_two_undecided_tickets_with_the_same_number_leave_the_checkout_to_neither(self) -> None:
        bug = self.live(2712, url=BUG.format(2712))
        other = self.live(2712, url=PRODUCT_ISSUE.format(2712))
        self._work(2712)

        with forge():
            sweep()

        assert not bug.worktrees.exists()
        assert not other.worktrees.exists()
