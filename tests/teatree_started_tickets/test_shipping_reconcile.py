"""The sweep registers the checkout a live ticket's work sits in as its worktree row, and never touches a checkout."""

import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.cleanup_proof import live_remote
from teatree.core.models import Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.loop.drain import set_worker_quiescing
from teatree.loop.shipping_hold_settle import settle_held_tickets
from teatree.started_tickets.shipping_hold import CHECKED_KEY
from teatree.started_tickets.sweep import run, sweep
from tests._shipping_kit import (
    Checkouts,
    SettleCase,
    checkout_state,
    forge,
    git,
    git_subcommands,
    reviewed,
    write_statements,
)
from tests.teatree_started_tickets.test_started_tickets import _ADEQUACY


def _action(ticket: Ticket, *, kind: str) -> str:
    return next(o.action for o in sweep() if o.ticket == ticket.pk and o.kind == kind)


class TestALiveTicketWithNoWorktreeRow(SettleCase):
    def test_gets_the_matching_checkout_as_its_row_and_its_real_branch_replaces_the_stale_recorded_one(self) -> None:
        ticket = self.live(30)
        ticket.merge_extra(set_keys={"branch": "30-old-name"})
        path = self.checkouts.cut("30-the-work", "30-real-branch", ahead=False)

        with forge() as asked:
            action = _action(ticket, kind="rowless")

        row = ticket.worktrees.get()
        extra = Ticket.objects.get(pk=ticket.pk).extra
        assert action == f"adopted {path}"
        assert (row.branch, row.extra["worktree_path"], row.repo_path) == (
            "30-real-branch",
            str(path),
            "example-factory",
        )
        assert extra["branch"] == "30-real-branch"
        assert "branches" not in extra
        assert CHECKED_KEY not in extra
        assert asked == []

    def test_is_found_by_its_ticket_directory_whatever_the_checkout_branch_is_called(self) -> None:
        ticket = self.live(53)
        self.checkouts.cut("53-the-work", "wip-branch", ahead=False)

        sweep()

        extra = Ticket.objects.get(pk=ticket.pk).extra
        assert ticket.worktrees.get().branch == "wip-branch"
        assert extra["branch"] == "wip-branch"
        assert "branches" not in extra

    def test_two_repos_on_different_branches_keep_the_first_as_the_ticket_branch_and_split_the_other(self) -> None:
        ticket = self.live(55)
        self.checkouts.cut("55-the-work", "55-backend", ahead=False)
        self.checkouts.cut("55-the-work", "55-frontend", ahead=False, repo="other-repo")

        sweep()

        extra = Ticket.objects.get(pk=ticket.pk).extra
        assert ticket.worktrees.count() == 2
        assert (extra["branch"], extra["branches"]) == ("55-backend", {"other-repo": "55-frontend"})

    def test_a_detached_checkout_is_not_adopted_and_no_branch_is_recorded_for_it(self) -> None:
        ticket = self.live(56)
        git(self.checkouts.cut("56-the-work", "56-the-work", ahead=False), "checkout", "-q", "--detach")

        action = _action(ticket, kind="rowless")

        extra = Ticket.objects.get(pk=ticket.pk).extra
        assert "was not adopted" in action
        assert not ticket.worktrees.exists()
        assert "branch" not in extra
        assert "branches" not in extra

    def test_a_ticket_adopted_and_then_scheduled_in_one_sweep_counts_as_one_ticket_acted_on(self) -> None:
        ticket = reviewed(59, state=Ticket.State.CODED)
        PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
        path = self.checkouts.cut("59-the-work", "59-the-work", ahead=False)
        base = git(path, "rev-parse", "origin/main")
        published = live_remote.LiveRemote(tips=frozenset({base}), heads={"origin/main": base})

        with forge(), patch.object(live_remote, "read_live_remote", return_value=published):
            acted = run()

        assert ticket.worktrees.count() == 1
        assert ticket.tasks.filter(status=Task.Status.PENDING).exists()
        assert acted == 1

    def test_is_found_by_its_branch_name_when_the_directory_carries_no_number(self) -> None:
        ticket = self.live(54)
        self.checkouts.cut("scratch", "54-the-work", ahead=False)

        sweep()

        assert ticket.worktrees.get().branch == "54-the-work"

    def test_is_found_by_its_recorded_branch_when_the_directory_is_named_for_another_ticket(self) -> None:
        ticket = self.live(31)
        ticket.merge_extra(set_keys={"branch": "feature-xyz"})
        self.checkouts.cut("97-signup-form", "feature-xyz", ahead=False)

        sweep()

        assert ticket.worktrees.get().branch == "feature-xyz"

    def test_an_ignored_ticket_gets_no_row(self) -> None:
        ticket = self.live(32, state=Ticket.State.IGNORED)
        self.checkouts.cut("32-the-work", "32-the-work", ahead=False)

        sweep()

        assert not ticket.worktrees.exists()

    def test_a_checkout_named_for_it_in_another_project_than_its_issue_becomes_its_row(self) -> None:
        ticket = self.live(33)
        other = Checkouts(Path(self.enterContext(tempfile.TemporaryDirectory())), slug="example-group/billingapi")
        path = other.cut("33-billingapi-work", "33-billingapi-work", ahead=True, repo="billingapi")
        self.enterContext(patch("teatree.started_tickets.workspace.worktree_root", return_value=other.root))

        sweep()

        row = ticket.worktrees.get()
        assert (row.repo_path, row.worktree_path) == ("billingapi", str(path.resolve()))
        assert Ticket.objects.get(pk=ticket.pk).repos == ["billingapi"]

    def test_a_ticket_with_no_issue_url_stays_held_with_no_row_even_beside_a_checkout_named_for_its_pk(self) -> None:
        ticket = self.held(34, url="")
        self.checkouts.cut(f"{ticket.pk}-self-improve", f"{ticket.pk}-self-improve", ahead=True)

        with forge():
            sweep()
        settle_held_tickets()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert not ticket.worktrees.exists()
        assert ticket.extra["shipping_hold"]["reason"].startswith("unverified: a checkout named for it")

    def test_two_matching_checkouts_of_one_repo_are_ambiguous_and_none_is_adopted(self) -> None:
        ticket = self.live(35)
        self.checkouts.cut("35-first", "35-first", ahead=False)
        self.checkouts.cut("35-second", "35-second", ahead=False)

        action = _action(ticket, kind="rowless")

        assert not ticket.worktrees.exists()
        assert "2 checkouts of example-factory match" in action

    def test_is_adopted_by_the_first_sweep_after_its_checkout_appears(self) -> None:
        ticket = self.live(36)
        sweep()
        self.checkouts.cut("36-the-work", "36-the-work", ahead=False)

        sweep()

        assert ticket.worktrees.count() == 1

    def test_a_refused_adoption_is_not_tried_again_inside_the_check_interval(self) -> None:
        ticket = self.live(46)
        path = self.checkouts.cut("46-the-work", "46-the-work", ahead=False)
        git(path, "checkout", "-q", "--detach")
        refused = _action(ticket, kind="rowless")
        git(path, "switch", "-q", "46-the-work")

        sweep()
        gated = ticket.worktrees.exists()
        with patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(minutes=20)):
            sweep()

        assert "was not adopted" in refused
        assert gated is False
        assert ticket.worktrees.count() == 1

    def test_a_ticket_with_nothing_to_adopt_opens_no_write_window(self) -> None:
        self.live(47)
        self.live(48)

        with CaptureQueriesContext(connection) as queries:
            sweep()

        assert write_statements(queries) == []

    def test_a_refused_ticket_inside_the_check_interval_opens_no_write_window(self) -> None:
        ticket = self.live(50)
        git(self.checkouts.cut("50-the-work", "50-the-work", ahead=False), "checkout", "-q", "--detach")
        refused = _action(ticket, kind="rowless")

        with CaptureQueriesContext(connection) as queries:
            sweep()

        assert "was not adopted" in refused
        assert write_statements(queries) == []

    def test_a_dry_run_says_what_it_would_adopt_and_writes_nothing(self) -> None:
        ticket = self.live(37)
        path = self.checkouts.cut("37-the-work", "37-the-work", ahead=False)

        actions = [o.action for o in sweep(dry_run=True) if o.ticket == ticket.pk and o.kind == "rowless"]

        assert actions == [f"none: would adopt {path}"]
        assert not ticket.worktrees.exists()

    def test_a_quiescing_worker_registers_nothing(self) -> None:
        ticket = self.live(38)
        self.checkouts.cut("38-the-work", "38-the-work", ahead=False)
        set_worker_quiescing(value=True)

        action = _action(ticket, kind="rowless")

        assert not ticket.worktrees.exists()
        assert action.startswith("none: claims are not admitted")

    def test_no_checkout_is_changed_by_any_of_it(self) -> None:
        ticket = self.live(39)
        path = self.checkouts.cut("39-the-work", "39-the-work", ahead=True)
        before = checkout_state(path)

        sweep()

        assert ticket.worktrees.exists()
        assert checkout_state(path) == before


class TestAHeldTicketWhoseRowsHoldNothing(SettleCase):
    def test_adopts_an_ahead_checkout_in_the_same_workspace_dir_and_is_released(self) -> None:
        stale = self.checkouts.cut("40-the-work", "40-old", ahead=False)
        ticket = self.held(40, row_at=stale, branch="40-old")
        self.checkouts.cut("40-the-work", "40-new", ahead=True, repo="other-repo")

        with forge():
            action = _action(ticket, kind="held")
        settle_held_tickets()

        ticket.refresh_from_db()
        assert action.startswith("adopted")
        assert ticket.worktrees.count() == 2
        assert (ticket.extra["branch"], ticket.extra["branches"]) == ("40-old", {"other-repo": "40-new"})
        assert "shipping_hold" not in ticket.extra
        assert [task.phase for task in ticket.tasks.filter(status=Task.Status.PENDING)] == ["shipping"]

    def test_adopts_a_checkout_holding_only_staged_work_and_queues_a_round_for_it(self) -> None:
        stale = self.checkouts.cut("45-the-work", "45-old", ahead=False)
        ticket = self.held(45, row_at=stale, branch="45-old")
        staged = self.checkouts.cut("45-the-work", "45-new", ahead=False, repo="other-repo")
        (staged / "fix.py").write_text("fixed = True\n")
        git(staged, "add", "fix.py")

        with forge():
            action = _action(ticket, kind="held")
        settle_held_tickets()

        ticket.refresh_from_db()
        assert action.startswith("adopted")
        assert "shipping_hold" not in ticket.extra
        assert [task.phase for task in ticket.tasks.filter(status=Task.Status.PENDING)] == ["planning"]
        assert ticket.extra[PLANNING_HANDOFF_KEY]["phase"] == "coding"

    def test_keeps_holding_and_names_the_remedy_when_the_ahead_checkout_sits_in_another_dir(self) -> None:
        stale = self.checkouts.cut("41-old", "41-old", ahead=False)
        ticket = self.held(41, row_at=stale, branch="41-old")
        ahead = self.checkouts.cut("41-new", "41-new", ahead=True, repo="other-repo")

        with forge():
            action = _action(ticket, kind="held")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert f"{ahead}" in action
        assert "workspace relocate" in action
        assert ticket.worktrees.count() == 1

    def test_a_checkout_that_is_already_a_row_does_not_make_a_second_one_of_its_repo_ambiguous(self) -> None:
        stale = self.checkouts.cut("44-old", "44-old", ahead=False)
        ticket = self.held(44, row_at=stale, branch="44-old")
        fresh = self.checkouts.cut("44-new", "44-new", ahead=True)

        with forge():
            action = _action(ticket, kind="held")

        assert f"{fresh} was not adopted" in action
        assert "checkouts of example-factory match" not in action

    def test_reading_the_commits_of_every_checkout_changes_nothing_in_any_of_them(self) -> None:
        stale = self.checkouts.cut("43-the-work", "43-old", ahead=False)
        ticket = self.held(43, row_at=stale, branch="43-old")
        joined = self.checkouts.cut("43-the-work", "43-new", ahead=True, repo="other-repo")
        foreign = self.checkouts.cut("43-elsewhere", "43-third", ahead=True, repo="third-repo")
        watched = (stale, joined, foreign)
        before = [checkout_state(path) for path in watched]

        with forge(), git_subcommands() as ran:
            sweep()

        assert ticket.worktrees.count() == 2
        assert [checkout_state(path) for path in watched] == before
        assert ran
        assert ran <= {"rev-parse", "rev-list", "symbolic-ref", "show-ref", "remote", "config"}

    def test_a_checkout_without_commits_ahead_is_not_added_beside_a_row(self) -> None:
        stale = self.checkouts.cut("42-the-work", "42-old", ahead=False)
        ticket = self.held(42, row_at=stale, branch="42-old")
        self.checkouts.cut("42-the-work", "42-new", ahead=False, repo="other-repo")

        with forge():
            sweep()

        assert ticket.worktrees.count() == 1
