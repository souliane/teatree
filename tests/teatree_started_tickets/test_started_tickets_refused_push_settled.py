"""A refused push is settled once the forge holds the branch, whoever pushed it: no retry, no debugging, no park."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase

from teatree.core.models import Task, Ticket
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.started_tickets import parks, push_job, recovery
from teatree.started_tickets import stranded as stranded_module
from tests._stranded_fixtures import BRANCH, Slot, git, push_jobs, pushes_of, run_worker, stand_no_worker_up, stranded
from tests.teatree_started_tickets.test_started_tickets import _outcome_of


def _active_phases(ticket: Ticket) -> list[str]:
    return [task.phase for task in ticket.tasks.filter(status__in=Task.Status.active())]


class TestARefusedPushWhoseBranchAnotherRoutePublished(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _refused(self, number: int, state: str) -> Ticket:
        """A push job the forge refused: the remote branch moved and its change conflicts with the local one."""
        ticket = stranded(self.slot, number, state)
        self.slot.diverge_origin(self.root, name="work.txt")
        _outcome_of(ticket)
        run_worker()
        [push] = pushes_of(push_jobs()[0])
        assert not push["landed"]
        return ticket

    def _published_by_another_route(self) -> None:
        """What a debugging run does: take the remote commit, keep the local change, push."""
        git("fetch", "-q", "origin", BRANCH, cwd=self.slot.path)
        git("merge", "-q", "-s", "ours", "--no-edit", "FETCH_HEAD", cwd=self.slot.path)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)

    def test_a_coded_ticket_gets_its_testing_task_on_the_next_sweep_and_spends_no_retry(self) -> None:
        ticket = self._refused(1301, Ticket.State.CODED)
        spent = {"retries": recovery.MAX_ATTEMPTS, "debugging": 0, "failure": "push refused"}
        ticket.merge_extra(
            set_keys={UNPUBLISHED_CHECKOUT_KEY: "1 commit is on no remote", parks.RECOVERY_KEY: {"push": spent}}
        )
        self._published_by_another_route()

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert _active_phases(ticket) == ["testing"]
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert recovery.states(ticket) == {}
        assert push_job.acted_on(ticket) == str(push_jobs()[0].id)
        assert len(push_jobs()) == 1

    def test_a_ticket_in_review_stays_where_it_is_and_its_job_is_done(self) -> None:
        ticket = self._refused(1302, Ticket.State.REVIEW_REQUESTED)
        self._published_by_another_route()

        _outcome_of(ticket)
        later = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert (later.kind == "stranded", _active_phases(ticket), len(push_jobs())) == (False, [], 1)
        assert "reopened_from" not in ticket.extra
        assert recovery.states(ticket) == {}

    def test_control_a_branch_still_ahead_of_the_forge_is_recovered_as_before(self) -> None:
        ticket = self._refused(1303, Ticket.State.CODED)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "cooling down" in outcome.action
        assert "push" in recovery.states(ticket)
        assert _active_phases(ticket) == []


class TestAParkForAnyPushCauseEndsOnceTheForgeHoldsTheWork(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path) -> None:
        self.slot = Slot.build(tmp_path)

    def test_a_checkout_or_remote_park_is_released_like_a_push_park(self) -> None:
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        for number, cause in ((1310, "checkout"), (1311, "remote")):
            with self.subTest(cause=cause):
                ticket = stranded(self.slot, number, Ticket.State.CODED)
                recovery.park(ticket, cause, f"{cause} failure")

                _outcome_of(ticket)

                ticket.refresh_from_db()
                assert not any(state.get("parked") for state in recovery.states(ticket).values())


class TestAPublishedBranchIsNeverParked(TestCase):
    """A push, remote or checkout cause asks the one answer to "is it published", read before any write lock."""

    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _published_with_cause(self, number: int, cause: str, *, parked: bool = False) -> Ticket:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        git("push", "-q", "origin", BRANCH, cwd=self.slot.path)
        state = {"retries": recovery.MAX_ATTEMPTS, "debugging": recovery.MAX_ATTEMPTS, "failure": "push refused"}
        ticket.merge_extra(
            set_keys={
                UNPUBLISHED_CHECKOUT_KEY: "1 commit is on no remote",
                parks.RECOVERY_KEY: {cause: {**state, "parked": True} if parked else state},
            }
        )
        return ticket

    def test_a_coded_ticket_at_its_push_limit_with_its_tip_on_the_remote_is_not_parked(self) -> None:
        ticket = self._published_with_cause(1311, "push")

        _outcome_of(ticket)
        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert recovery.states(ticket) == {}
        assert _active_phases(ticket) == ["testing"]
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert parks.PARK_LABEL not in (ticket.extra.get("labels") or [])

    def test_an_unparked_checkout_cause_with_no_landed_job_is_removed_once_published(self) -> None:
        ticket = self._published_with_cause(1312, "checkout")

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert "checkout" not in recovery.states(ticket)
        assert push_jobs() == []

    def test_a_second_row_whose_checkout_cannot_be_read_keeps_the_park(self) -> None:
        ticket = self._published_with_cause(1313, "push", parked=True)
        ticket.worktrees.create(
            overlay=ticket.overlay,
            repo_path="example-client",
            branch=BRANCH,
            extra={"worktree_path": str(self.root / "gone")},
        )

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert not parks.published(ticket)
        assert recovery.states(ticket)["push"].get("parked") is True

    def test_control_a_commit_missing_from_the_remote_removes_no_cause(self) -> None:
        ticket = self._published_with_cause(1314, "push", parked=True)
        self.slot.commit("later.txt")

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert recovery.states(ticket)["push"].get("parked") is True

    def test_the_published_read_runs_outside_any_transaction(self) -> None:
        ticket = self._published_with_cause(1315, "checkout")
        depth = len(connection.atomic_blocks)
        seen: list[int] = []
        reading = stranded_module.Checkout.reading

        def recorded(checkout: stranded_module.Checkout, *args: object, **kwargs: object) -> object:
            seen.append(len(connection.atomic_blocks))
            return reading(checkout, *args, **kwargs)

        with patch.object(stranded_module.Checkout, "reading", recorded):
            assert parks.settle_published(ticket)
            recovery.reset_completed(ticket)

        assert seen
        assert set(seen) == {depth}


def test_recovery_and_the_ladder_ask_the_one_published_answer() -> None:
    started = Path(parks.__file__).parent
    for module in ("recovery.py", "ladder.py"):
        source = (started / module).read_text(encoding="utf-8")
        assert ".reading(" not in source
        assert "checkouts_of(" not in source
