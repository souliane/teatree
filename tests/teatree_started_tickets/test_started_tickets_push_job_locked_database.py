"""A stranded push that meets a locked control database waits the lock out instead of failing the job."""

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import OperationalError

from teatree.core.forge_push import PushOutcome
from teatree.core.modelkit import db_retry
from teatree.core.models import LoopLease, Ticket
from teatree.started_tickets import push_job
from tests._control_db_fixtures import ControlDbUnderContention
from tests._row_lock import row_locked_by_another_session
from tests._stranded_fixtures import BRANCH, Slot, stand_no_worker_up, stranded


class TestAPushJobMeetsALockedControlDatabase(ControlDbUnderContention):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def _queued(self, number: int) -> tuple[Ticket, list[push_job.Request]]:
        ticket = stranded(self.slot, number, Ticket.State.CODED)
        return ticket, [push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=self.slot.local_head)]

    @staticmethod
    def _reservation(ticket: Ticket) -> LoopLease:
        lease, _created = LoopLease.objects.get_or_create(name=push_job.reservation_name(ticket.pk))
        return lease

    def _hold_the_reservation_for_a_while(self, ticket: Ticket) -> threading.Timer:
        return self._hold_the_row_for_a_while(LoopLease._meta.db_table, self._reservation(ticket).pk)

    def test_the_job_takes_its_reservation_once_the_lock_clears_and_the_push_lands(self) -> None:
        ticket, requests = self._queued(830)
        self._hold_the_reservation_for_a_while(ticket)

        recorded = push_job.push_stranded_branches.func(ticket.pk, requests)

        assert [push["landed"] for push in recorded["pushes"]] == [True]
        assert self.slot.origin_head == self.slot.local_head
        assert LoopLease.objects.get(name=push_job.reservation_name(ticket.pk)).owner == ""

    def test_a_push_that_landed_while_the_lock_was_held_is_still_recorded_and_hands_its_reservation_back(self) -> None:
        ticket, requests = self._queued(832)
        real_push = push_job.push_branch

        def push_then_lock(**given: object) -> PushOutcome:
            outcome = real_push(**given)
            self._hold_the_reservation_for_a_while(ticket)
            return outcome

        with patch.object(push_job, "push_branch", push_then_lock):
            recorded = push_job.push_stranded_branches.func(ticket.pk, requests)

        assert [push["landed"] for push in recorded["pushes"]] == [True]
        assert LoopLease.objects.get(name=push_job.reservation_name(ticket.pk)).owner == ""

    def test_a_lock_that_outlasts_the_wait_fails_the_job_with_the_lock_error(self) -> None:
        ticket, requests = self._queued(831)

        with (
            row_locked_by_another_session(LoopLease._meta.db_table, self._reservation(ticket).pk),
            patch.object(db_retry, "_WAIT_BUDGET", 0.0),
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            push_job.push_stranded_branches.func(ticket.pk, requests)

        assert self.slot.origin_head != self.slot.local_head
