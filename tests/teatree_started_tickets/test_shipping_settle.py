"""The sweep only places a held ticket's checkout; core's settle pass alone decides what happens to the hold."""

import datetime as dt
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.core.models import DeferredQuestion, Ticket
from teatree.forge_client import gitlab_client
from teatree.loop.drain import set_worker_quiescing
from teatree.started_tickets.settle import Settler
from teatree.started_tickets.shipping_hold import CHECKED_KEY
from teatree.started_tickets.sweep import sweep
from tests._shipping_kit import SettleCase, complete_review, forge, git, reviewed, row, write_statements


def _placements(ticket: Ticket, *, dry_run: bool = False) -> list[str]:
    return [o.action for o in sweep(dry_run=dry_run) if o.ticket == ticket.pk and o.kind == "held"]


class TestAHeldTicket(SettleCase):
    def test_is_never_decided_by_the_sweep_whatever_its_rows_hold(self) -> None:
        ticket = self.held(1, row_at="/gone")
        hold = ticket.extra["shipping_hold"]

        sweep()
        sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"] == hold
        assert not DeferredQuestion.objects.exists()

    def test_with_no_row_gets_the_checkout_its_work_sits_in_adopted_and_stays_held(self) -> None:
        ticket = self.held(14)
        path = self.checkouts.cut("14-the-work", "14-the-work", ahead=True)

        actions = _placements(ticket)

        ticket.refresh_from_db()
        assert [action.startswith("adopted") for action in actions] == [True]
        assert Path(ticket.worktrees.get().extra["worktree_path"]).resolve() == path.resolve()
        assert "shipping_hold" in ticket.extra

    def test_whose_checkout_gitdir_cannot_be_reached_is_not_adopted(self) -> None:
        ticket = self.held(16)
        path = self.checkouts.cut("16-the-work", "16-the-work", ahead=True)
        (path / ".git").write_text("gitdir: /not/mounted/here/clones/example-factory/.git/worktrees/16-the-work\n")

        sweep()

        assert not Ticket.objects.get(pk=ticket.pk).worktrees.exists()


class TestARefusedAdoption(SettleCase):
    def test_is_stamped_once_and_not_read_again_inside_the_check_interval(self) -> None:
        ticket = self.held(27)
        git(self.checkouts.cut("27-the-work", "27-the-work", ahead=True), "checkout", "-q", "--detach")

        with CaptureQueriesContext(connection) as first:
            sweep()
        with CaptureQueriesContext(connection) as second:
            again = _placements(ticket)
        with patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(minutes=20)):
            later = _placements(ticket)

        ticket_writes = [sql for sql in write_statements(first) if sql.startswith('UPDATE "teatree_ticket"')]
        assert len(ticket_writes) == 1
        assert CHECKED_KEY in Ticket.objects.get(pk=ticket.pk).extra
        assert again == []
        assert not [sql for sql in write_statements(second) if sql.startswith('UPDATE "teatree_ticket"')]
        assert len(later) == 1


class TestTheSweep(SettleCase):
    def test_reads_no_forge_while_a_review_completes(self) -> None:
        ticket = reviewed(20)
        row(ticket, "/gone")

        with patch.object(gitlab_client.pooled_http, "request", side_effect=AssertionError("the forge was read")):
            complete_review(ticket)

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.SELF_REVIEWED

    def test_runs_no_git_at_all_while_a_review_of_a_rowless_ticket_completes(self) -> None:
        ticket = reviewed(24)

        with (
            patch("teatree.utils.git_run.run_allowed_to_fail", side_effect=AssertionError("git ran")),
            patch("teatree.utils.git_run.run_checked", side_effect=AssertionError("git ran")),
            patch.object(gitlab_client.pooled_http, "request", side_effect=AssertionError("the forge was read")),
        ):
            complete_review(ticket)

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.SELF_REVIEWED

    def test_a_quiescing_worker_adopts_nothing(self) -> None:
        ticket = self.held(22)
        self.checkouts.cut("22-the-work", "22-the-work", ahead=True)
        set_worker_quiescing(value=True)

        [action] = _placements(ticket)

        assert "claims are not admitted" in action
        assert not Ticket.objects.get(pk=ticket.pk).worktrees.exists()

    def test_a_dry_run_says_what_it_would_adopt_and_writes_nothing(self) -> None:
        ticket = self.held(23)
        path = self.checkouts.cut("23-the-work", "23-the-work", ahead=True)

        assert _placements(ticket, dry_run=True) == [f"none: would adopt {path}"]
        assert not Ticket.objects.get(pk=ticket.pk).worktrees.exists()

    def test_leaves_a_ticket_the_sweep_has_already_acted_on_this_pass(self) -> None:
        ticket = self.held(26)
        self.checkouts.cut("26-the-work", "26-the-work", ahead=True)

        with forge() as asked:
            settled = Settler(now=timezone.now(), dry_run=False).run(skip={ticket.pk})

        ticket.refresh_from_db()
        assert (settled, asked) == ([], [])
        assert not ticket.worktrees.exists()
        assert CHECKED_KEY not in ticket.extra
