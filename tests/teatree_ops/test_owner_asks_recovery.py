"""A coordinator killed mid-duty: after the restart each unfinished ask has one worker and one lost-worker record."""

import datetime as dt
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.core.models import Task
from teatree.core.repair_loop import MAX_REOFFERS
from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import DispatchOutcome, OwnerAskDispatch
from teatree.ops.models.owner_ask_vocabulary import AskState, EventKind
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase, ask_in, tick


class Killed(BaseException):
    pass


def _active_workers(ask: OwnerAsk) -> int:
    return Task.objects.filter(
        owner_ask_dispatches__ask=ask, owner_ask_dispatches__outcome=DispatchOutcome.RUNNING
    ).count()


def _worker_dies_holding_its_claim(task: Task) -> None:
    task.refresh_from_db()
    task.claim(claimed_by="worker-that-dies")
    Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - dt.timedelta(minutes=1))


class TestACoordinatorKilledMidDutyRecoversEachItemOnce(OwnerWithTheLoopOnTestCase):
    def test_a_tick_killed_after_the_dispatch_row_exists_recovers_the_ask_once_on_restart(self) -> None:
        ask = ask_in(AskState.PLANNED)
        with patch.object(Task.objects, "create", side_effect=Killed), pytest.raises(Killed):
            tick()

        assert not OwnerAskDispatch.objects.exists()
        assert not ask.events.filter(kind=EventKind.DISPATCHED).exists()

        tick()
        tick()

        ask.refresh_from_db()
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
        assert _active_workers(ask) == 1
        assert ask.events.filter(kind=EventKind.DISPATCHED).count() == 1
        assert (ask.state, ask.generation) == (AskState.PLANNED, 0)

    def test_a_worker_that_dies_holding_its_claim_is_reoffered_until_core_gives_up_then_recorded_lost_once(
        self,
    ) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        tick()
        worker = Task.objects.get(owner_ask_dispatches__ask=ask)
        evidence_before = OwnerAsk.objects.get(pk=ask.pk).last_evidence_at

        for _ in range(MAX_REOFFERS):
            _worker_dies_holding_its_claim(worker)
            run_boot_sweeps()
            tick()
            worker.refresh_from_db()
            assert worker.status == Task.Status.PENDING
            assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1
            assert not ask.events.filter(kind=EventKind.WORKER_LOST).exists()

        _worker_dies_holding_its_claim(worker)
        run_boot_sweeps()
        OwnerAskDispatch.objects.settle_finished()
        tick()
        tick()

        ask.refresh_from_db()
        lost, replacement = OwnerAskDispatch.objects.filter(ask=ask)
        assert (lost.outcome, lost.task_id) == (DispatchOutcome.WORKER_LOST, worker.pk)
        assert (replacement.outcome, replacement.generation) == (DispatchOutcome.RUNNING, 1)
        assert ask.events.filter(kind=EventKind.WORKER_LOST).count() == 1
        assert _active_workers(ask) == 1
        assert (ask.state, ask.generation, ask.last_evidence_at) == (AskState.IN_FLIGHT, 1, evidence_before)
