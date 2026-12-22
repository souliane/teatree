"""``worktree repair-container-paths``: rows registered at a directory holding other runs are repointed, once.

The fixture is the shape found on a live box: an ``--adopt`` run from the home directory left a row whose
checkout AND clone are the home directory, under a repo name that is the home directory's basename.
"""

import os
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Worktree
from teatree.core.worktree.occupancy import acquire
from tests.factories import TicketFactory, WorktreeFactory


class RepairContainerPathsTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = Path.home().resolve()
        self.workspace = self.home / "workspace"
        self.enterContext(patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(self.workspace)}))
        self.clone = self.workspace / "billingapi"
        (self.clone / ".git").mkdir(parents=True, exist_ok=True)
        ticket = TicketFactory(
            issue_url="https://gitlab.com/acme/integration/billingapi/-/work_items/76", repos=["home"]
        )
        self.bogus = WorktreeFactory(
            ticket=ticket,
            repo_path="home",
            branch="data/record-a-run",
            extra={"worktree_path": str(self.home), "clone_path": str(self.home), "branch_note": "kept"},
        )
        healthy_checkout = self.workspace / "t3-workspaces" / "overlay" / "other-ticket" / "billingapi"
        healthy_checkout.mkdir(parents=True)
        self.healthy_extra = {"worktree_path": str(healthy_checkout), "clone_path": str(self.clone)}
        self.healthy = WorktreeFactory(repo_path="billingapi", extra=self.healthy_extra)

    def run_cmd(self, *args: str) -> str:
        out = StringIO()
        call_command("worktree", "repair-container-paths", *args, stdout=out)
        return out.getvalue()

    def fresh(self, row: Worktree) -> Worktree:
        return Worktree.objects.get(pk=row.pk)

    def test_the_dry_run_names_the_row_and_changes_nothing(self) -> None:
        out = self.run_cmd()

        assert f"WOULD REPOINT worktree {self.bogus.pk}" in out
        assert "home directory" in out
        assert self.fresh(self.bogus).extra["worktree_path"] == str(self.home)

    def test_apply_repoints_the_row_to_the_clone_its_ticket_names_and_keeps_its_branch(self) -> None:
        out = self.run_cmd("--apply")

        assert f"REPOINTED worktree {self.bogus.pk}" in out
        row = self.fresh(self.bogus)
        assert (row.repo_path, row.branch, row.state) == ("billingapi", "data/record-a-run", Worktree.State.CREATED)
        assert row.extra == {"clone_path": str(self.clone), "branch_note": "kept"}
        assert self.fresh(self.healthy).extra == self.healthy_extra

    def test_apply_drops_the_path_from_the_tickets_adopt_and_provision_maps(self) -> None:
        ticket = self.bogus.ticket
        ticket.extra = {
            **(ticket.extra or {}),
            "adopt": {"home": str(self.home)},
            "provision": {"home": str(self.home), "other": "/elsewhere/other"},
        }
        ticket.save()

        self.run_cmd("--apply")

        ticket.refresh_from_db()
        assert ticket.extra["adopt"] == {}
        assert ticket.extra["provision"] == {"other": "/elsewhere/other"}

    def test_a_row_of_a_ticket_filed_in_a_tracker_project_keeps_its_own_repository(self) -> None:
        for name in ("tracker", "example-product"):
            (self.workspace / name / ".git").mkdir(parents=True, exist_ok=True)
        ticket = TicketFactory(issue_url="https://gitlab.com/acme/tracker/-/issues/27", repos=["example-product"])
        row = WorktreeFactory(
            ticket=ticket,
            repo_path="example-product",
            branch="27-fix",
            extra={"worktree_path": str(self.home), "clone_path": str(self.home)},
        )

        self.run_cmd("--apply")

        fresh = self.fresh(row)
        assert fresh.repo_path == "example-product"
        assert fresh.extra["clone_path"] == str(self.workspace / "example-product")

    def test_a_row_whose_own_clone_is_missing_keeps_its_repository_and_is_not_moved_to_the_tracker(self) -> None:
        (self.workspace / "tracker" / ".git").mkdir(parents=True, exist_ok=True)
        ticket = TicketFactory(issue_url="https://gitlab.com/acme/tracker/-/issues/81", repos=["example-product"])
        row = WorktreeFactory(
            ticket=ticket,
            repo_path="example-product",
            branch="81-fix",
            extra={"worktree_path": str(self.home), "clone_path": str(self.home)},
        )

        self.run_cmd("--apply")

        fresh = self.fresh(row)
        assert fresh.repo_path == "example-product"
        assert "clone_path" not in fresh.extra
        assert "worktree_path" not in fresh.extra

    def test_an_ordinary_clone_path_named_like_the_repository_does_not_move_the_row_to_the_tracker(self) -> None:
        (self.workspace / "tracker" / ".git").mkdir(parents=True, exist_ok=True)
        ticket = TicketFactory(issue_url="https://gitlab.com/acme/tracker/-/issues/82", repos=["example-product"])
        row = WorktreeFactory(
            ticket=ticket,
            repo_path="example-product",
            branch="82-fix",
            extra={"worktree_path": str(self.home), "clone_path": str(self.workspace / "example-product")},
        )

        self.run_cmd("--apply")

        fresh = self.fresh(row)
        assert fresh.repo_path == "example-product"
        assert "worktree_path" not in fresh.extra

    def test_a_second_apply_finds_nothing_left_to_repair(self) -> None:
        self.run_cmd("--apply")

        assert "No registered worktree records a path that holds other runs" in self.run_cmd("--apply")

    def test_a_row_a_live_run_holds_is_reported_and_left_alone(self) -> None:
        acquire(self.bogus, holder="task:7", holder_session="s7", lease_seconds=600)

        out = self.run_cmd("--apply")

        assert f"KEPT worktree {self.bogus.pk}" in out
        assert self.fresh(self.bogus).extra["worktree_path"] == str(self.home)
