"""Tests for ``teatree.started_tickets.pr_chain``."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

import pytest
from django.test import TestCase

from teatree.core.models import Ticket, Worktree
from teatree.core.runners.ship import resolve_ship_worktree
from teatree.started_tickets.pr_chain import WorktreeAdopter

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra


def _make_terminal_ticket(state: str = Ticket.State.PR_OPENED) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="example",
        issue_url="https://example.com/work_items/74",
        repos=["example-product"],
        extra={"branch": "ac/chain-1"},
    )
    ticket.state = state
    ticket.save(update_fields=["state"])
    return ticket


class TestWorktreeAdopterTerminal(TestCase):
    def setUp(self) -> None:
        self.ticket = _make_terminal_ticket()
        self.tmp_dir = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_adopts_orphan_worktree_for_shipped_ticket(self) -> None:
        wt_path = self.tmp_dir / "mr2"
        wt_path.mkdir()
        adopter = WorktreeAdopter(self.ticket, "ac/chain-2", "example-product", wt_path)

        result = adopter.adopt()

        assert result.adopted is True
        assert result.worktree_id is not None
        attached = Worktree.objects.get(pk=result.worktree_id)
        assert attached.ticket_id == self.ticket.pk
        assert attached.branch == "ac/chain-2"
        assert attached.repo_path == "example-product"
        assert attached.extra == {"worktree_path": str(wt_path)}
        assert attached.overlay == self.ticket.overlay

    def test_records_invoking_branch_for_resolve_ship_worktree(self) -> None:
        wt_path = self.tmp_dir / "mr2"
        wt_path.mkdir()
        adopter = WorktreeAdopter(self.ticket, "ac/chain-2", "example-product", wt_path)

        adopter.adopt()

        self.ticket.refresh_from_db()
        assert (self.ticket.extra or {}).get("ship_invoking_branch") == "ac/chain-2"

    def test_each_terminal_state_is_adoptable(self) -> None:
        wt_root = self.tmp_dir
        for idx, state in enumerate(WorktreeAdopter.TERMINAL_STATES):
            ticket = Ticket.objects.create(
                overlay="example",
                issue_url=f"https://example.com/work_items/9000{idx}",
                repos=["example-product"],
                extra={"branch": f"ac/chain-{idx}-1"},
            )
            ticket.state = state
            ticket.save(update_fields=["state"])
            wt_path = wt_root / f"chain-{idx}"
            wt_path.mkdir()
            adopter = WorktreeAdopter(ticket, f"ac/chain-{idx}-2", "example-product", wt_path)

            result = adopter.adopt()

            assert result.adopted is True, f"adoption refused for terminal state {state!r}"


class TestWorktreeAdopterRejections(TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_refuses_non_terminal_ticket(self) -> None:
        ticket = Ticket.objects.create(
            overlay="example",
            issue_url="https://example.com/work_items/9100",
            extra={"branch": "ac/chain-1"},
        )
        wt_path = self.tmp_dir / "wt"
        wt_path.mkdir()
        adopter = WorktreeAdopter(ticket, "ac/chain-2", "example-product", wt_path)

        result = adopter.adopt()

        assert result.adopted is False
        assert "not terminal" in result.reason
        assert Worktree.objects.filter(ticket=ticket).count() == 0

    def test_refuses_when_worktree_path_missing(self) -> None:
        ticket = _make_terminal_ticket()
        ticket.issue_url = "https://example.com/work_items/9200"
        ticket.save(update_fields=["issue_url"])
        missing = self.tmp_dir / "does-not-exist"
        adopter = WorktreeAdopter(ticket, "ac/chain-2", "example-product", missing)

        result = adopter.adopt()

        assert result.adopted is False
        assert "does not exist on disk" in result.reason

    def test_idempotent_when_row_already_attached(self) -> None:
        ticket = _make_terminal_ticket()
        ticket.issue_url = "https://example.com/work_items/9300"
        ticket.save(update_fields=["issue_url"])
        wt_path = self.tmp_dir / "wt"
        wt_path.mkdir()
        existing = Worktree.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            repo_path="example-product",
            branch="ac/chain-2",
            extra={"worktree_path": str(wt_path)},
        )
        adopter = WorktreeAdopter(ticket, "ac/chain-2", "example-product", wt_path)

        result = adopter.adopt()

        assert result.adopted is False
        assert result.worktree_id == existing.pk
        assert Worktree.objects.filter(ticket=ticket).count() == 1


@pytest.mark.django_db
class TestAntiVacuousRedRepro:
    """If the buggy code path were left in (no adoption) ``pr create`` is blocked.

    Demonstrates the bug surface this fix unblocks: the terminal ticket has zero
    attached worktree rows, so ``ticket.worktrees.first()`` (the teatree-core
    pr.py check) is ``None`` and the command returns ``WorktreeMissingError``.
    Post-fix the same ticket has a row → the gate passes.
    """

    def test_a_terminal_ticket_has_no_worktree(self) -> None:
        ticket = _make_terminal_ticket()
        assert ticket.worktrees.first() is None

    def test_post_fix_terminal_ticket_has_attached_worktree(self, tmp_path: Path) -> None:
        ticket = _make_terminal_ticket()
        wt_path = tmp_path / "mr2"
        wt_path.mkdir()
        WorktreeAdopter(ticket, "ac/chain-2", "example-product", wt_path).adopt()

        assert ticket.worktrees.first() is not None


@pytest.mark.django_db
class TestAdoptionRefreshesInvokingBearings:
    """Regression: the PATH outranks the branch, so a stale one must not survive adoption."""

    def test_resolver_picks_the_adopted_row_over_the_prior_mrs_surviving_row(self, tmp_path: Path) -> None:
        ticket = _make_terminal_ticket()
        mr1_path = tmp_path / "mr1"
        mr1_path.mkdir()
        Worktree.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            repo_path="example-product",
            branch="ac/chain-1",
            extra={"worktree_path": str(mr1_path)},
        )
        ticket.merge_extra(set_keys={"ship_invoking_branch": "ac/chain-1", "ship_invoking_path": str(mr1_path)})
        mr2_path = tmp_path / "mr2"
        mr2_path.mkdir()

        result = WorktreeAdopter(ticket, "ac/chain-2", "example-product", mr2_path).adopt()

        ticket.refresh_from_db()
        extra = cast("TicketExtra", ticket.extra or {})
        assert extra.get("ship_invoking_path") == str(mr2_path)
        resolved = resolve_ship_worktree(ticket, extra)
        assert resolved is not None
        assert resolved.pk == result.worktree_id
