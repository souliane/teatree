"""A follow-up of work already running takes the seat its parent freed; new work still queues by rank.

Driven through the real claim, completion and admission walk; only the measured host, the quota
and the runner are pinned.
"""

import datetime as dt
import time
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.usage_window import record_park
from teatree.core import agent_admission as gate_mod
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import EMERGENCY_SEAT_CAP, Decision, seat_bound
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission_in_flight import MAX_IMMEDIATE_HOPS, live_seat_cap, seat_continuations
from teatree.core.agent_admission import agent_admission_verdict
from teatree.core.managers_admission import RunPlaces
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import DEPLOY_CHECKPOINT_PARK_PREFIX
from teatree.task_queues import LOOP_LANE_TASK_QUEUE
from tests._machine_probe import measured_line, pinned_capacity_inputs
from tests.factories import record_test_plan
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL

_BOUND = 4
_SLOTS = 8
_DEPLOY_PARK = f"{DEPLOY_CHECKPOINT_PARK_PREFIX}this worker's generation 1a1a1a1a1a1a is draining"


class _InFlightCase(TestCase):
    def setUp(self) -> None:
        self.lines = pinned_capacity_inputs()
        self.slots = _SLOTS
        self.state: dict[str, object] = {"count": _BOUND, "reason": "headroom"}
        for target, name, value in (
            (gate_mod, "read_quota_signal", lambda: HEALTHY_QUOTA_SIGNAL),
            (gate_mod, "read_capacity", self._measured),
            (hooks, "capacity", lambda: RunPlaces(self.slots)),
            (measured_runtime, "_fresh_state", lambda now: {**self.state, "decided_at": now}),
        ):
            pinned = patch.object(target, name, value)
            pinned.start()
            self.addCleanup(pinned.stop)
        runner = patch.object(task_dispatch_mod, "execute_task")
        self.runner = runner.start()
        self.addCleanup(runner.stop)

    def _measured(self, _running: int) -> Decision:
        return Decision(_BOUND, "headroom", _BOUND, hold=False, inputs=self.lines)

    def _row(self, phase: str, *, status: str = Task.Status.PENDING, ticket: Ticket | None = None) -> Task:
        owner = ticket or Ticket.objects.create()
        return Task.objects.create(
            ticket=owner,
            session=Session.objects.create(ticket=owner),
            phase=phase,
            status=status,
            claimed_by="loop" if status == Task.Status.CLAIMED else "",
            lease_expires_at=timezone.now() + dt.timedelta(hours=1) if status == Task.Status.CLAIMED else None,
        )

    def _running_planning(self) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR)
        record_test_plan(ticket)
        task = self._row("planning", ticket=ticket)
        task.claim(claimed_by="loop")
        return task

    def _fill(self, seats: int) -> None:
        for _ in range(seats):
            self._row("coding", status=Task.Status.CLAIMED)

    def _queue(self, rows: int) -> list[Task]:
        return [self._row("reviewing") for _ in range(rows)]

    def _follow_up_of(self, parent: Task) -> Task:
        return Task.objects.get(parent_task=parent, phase="coding")

    def _waiting_follow_up(
        self, *, started: bool, hops: int = 0, ended_ago: dt.timedelta = dt.timedelta(minutes=1), phase: str = "coding"
    ) -> Task:
        """A pending round behind a completed parent, the ranked walk already full so only the pre-pass can seat it."""
        self._fill(_BOUND)
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR)
        if started:
            record_test_plan(ticket)
        session, now, ancestor = Session.objects.create(ticket=ticket), timezone.now(), None
        for _ in range(hops):
            ancestor = Task.objects.create(
                ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED,
                parent_task=ancestor, admitted_at=now,
            )  # fmt: skip
        parent = Task.objects.create(
            ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED,
            parent_task=ancestor, admitted_at=now,
        )  # fmt: skip
        TaskAttempt.objects.create(task=parent, ended_at=now - ended_ago, exit_code=0)
        return Task.objects.create(ticket=ticket, session=session, phase=phase, parent_task=parent)

    @staticmethod
    def _seated(task: Task) -> bool:
        task.refresh_from_db()
        return task.admitted_at is not None

    def _dispatched(self, task: Task) -> bool:
        return any(call.args == (task.pk, task.phase) for call in self.runner.using.return_value.enqueue.call_args_list)


class TestContinuationsRespectTheMeasuredCount(_InFlightCase):
    def test_pending_continuations_cannot_inflate_the_next_reading(self) -> None:
        with patch.object(hooks, "capacity", RunPlaces):
            follow_up = self._waiting_follow_up(started=True)
            task_dispatch_mod.admit_waiting_tasks(at="measured places full")
            assert not self._seated(follow_up)

            self.state["count"] = _BOUND + 2
            task_dispatch_mod.admit_waiting_tasks(at="only the expedited place")
            assert not self._seated(follow_up)

            self.state["count"] = _BOUND + 3
            task_dispatch_mod.admit_waiting_tasks(at="one more ordinary place")
            assert self._seated(follow_up)


class TestAFollowUpUsesTheSamePlacesForEitherSize(_InFlightCase):
    def setUp(self) -> None:
        super().setUp()
        places = patch.object(hooks, "capacity", lambda: RunPlaces(_BOUND))
        places.start()
        self.addCleanup(places.stop)

    def test_an_agent_follow_up_waits_while_every_agent_place_is_taken(self) -> None:
        follow_up = self._waiting_follow_up(started=True)

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert not self._seated(follow_up)

    def test_an_e2e_follow_up_waits_while_every_place_is_taken(self) -> None:
        follow_up = self._waiting_follow_up(started=True, phase="e2e")

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert not self._seated(follow_up)

        with patch.object(hooks, "capacity", lambda: RunPlaces(_BOUND + 1)):
            task_dispatch_mod.admit_waiting_tasks(at="one more place")

        assert self._seated(follow_up)


class TestAFollowUpStartsAtOnce(_InFlightCase):
    def test_the_follow_up_takes_its_parents_seat_ahead_of_a_long_queue(self) -> None:
        parent = self._running_planning()
        self._fill(_BOUND - 1)
        queue = self._queue(10)

        parent.complete_with_attempt(exit_code=0)

        follow_up = self._follow_up_of(parent)
        assert self._seated(follow_up)
        assert self._dispatched(follow_up)
        assert not any(self._seated(row) for row in queue)

    def test_a_new_ticket_still_queues_behind_the_bound(self) -> None:
        self._fill(_BOUND)

        newcomer = self._row("coding")

        assert not self._seated(newcomer)


class TestARunADeployParkedStartsAgainFirst(_InFlightCase):
    def _park(self, reason: str, *, prior_reason: str = "") -> tuple[Task, list[Task]]:
        running = self._running_planning()
        Task.objects.filter(pk=running.pk).update(admitted_at=timezone.now() - dt.timedelta(hours=1))
        running.refresh_from_db()
        self._fill(_BOUND - 1)
        queue = self._queue(10)
        self.runner.using.return_value.enqueue.reset_mock()
        if prior_reason:
            TaskAttempt.objects.create(task=running, error=prior_reason, ended_at=timezone.now(), exit_code=1)
        record_park(running, reason=reason, not_before=timezone.now())
        task_dispatch_mod.admit_waiting_tasks(at="queue drain")
        return running, queue

    def test_it_retakes_a_seat_ahead_of_an_older_queue(self) -> None:
        parked, queue = self._park(_DEPLOY_PARK)

        assert self._dispatched(parked)
        assert not any(self._dispatched(row) for row in queue)

    def test_it_takes_the_last_seat_ahead_of_an_older_ordinary_follow_up(self) -> None:
        self.slots = _BOUND
        follow_up = self._waiting_follow_up(started=True)
        running = self._running_planning()
        record_park(running, reason=_DEPLOY_PARK, not_before=timezone.now())
        finished = Task.objects.filter(status=Task.Status.CLAIMED).order_by("pk").first()
        assert finished is not None
        Task.objects.filter(pk=finished.pk).update(status=Task.Status.COMPLETED)

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert self._dispatched(running)
        assert not self._dispatched(follow_up)

    def test_a_run_parked_for_another_reason_queues_by_rank(self) -> None:
        parked, _queue = self._park("limit_parked: subscription_session: window spent")

        assert not self._dispatched(parked)

    def test_a_later_park_replaces_an_older_deploy_checkpoint_for_admission(self) -> None:
        parked, _queue = self._park("limit_parked: subscription_session: window spent", prior_reason=_DEPLOY_PARK)

        assert not self._dispatched(parked)


class TestTheFollowUpStillWaitsOnTheDangerGates(_InFlightCase):
    def test_it_waits_when_memory_is_under_its_danger_line(self) -> None:
        self.lines["cgroup.memory.available"] = measured_line(3.0, 4.0)
        parent = self._running_planning()
        self._fill(_BOUND - 1)

        parent.complete_with_attempt(exit_code=0)

        assert not self._seated(self._follow_up_of(parent))

    def test_it_waits_while_a_peril_is_recorded(self) -> None:
        parent = self._running_planning()
        self._fill(_BOUND - 1)
        self.state = {"count": _BOUND, "reason": "peril: memory.available", "peril_at": time.time()}

        parent.complete_with_attempt(exit_code=0)

        assert not self._seated(self._follow_up_of(parent))

    def test_it_waits_when_memory_is_unmeasured(self) -> None:
        self.lines = {}
        parent = self._running_planning()
        self._fill(_BOUND - 1)

        parent.complete_with_attempt(exit_code=0)

        assert not self._seated(self._follow_up_of(parent))

    def test_it_waits_when_every_installed_slot_is_live(self) -> None:
        self.slots = _BOUND
        parent = self._running_planning()
        self._fill(_BOUND)

        parent.complete_with_attempt(exit_code=0)

        assert not self._seated(self._follow_up_of(parent))


class TestOneTicketCannotHoldEverySeat(_InFlightCase):
    def test_a_ticket_with_another_live_seat_does_not_continue_at_once(self) -> None:
        parent = self._running_planning()
        self._row("reviewing", status=Task.Status.CLAIMED, ticket=parent.ticket)
        self._fill(_BOUND - 2)

        parent.complete_with_attempt(exit_code=0)

        assert not self._seated(self._follow_up_of(parent))

    def test_a_ticket_not_started_past_its_immediate_hops_rejoins_the_queue(self) -> None:
        follow_up = self._waiting_follow_up(started=False, hops=MAX_IMMEDIATE_HOPS)

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert not self._seated(follow_up)

    def test_a_started_ticket_past_its_immediate_hops_still_continues(self) -> None:
        follow_up = self._waiting_follow_up(started=True, hops=MAX_IMMEDIATE_HOPS)

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert self._seated(follow_up)

    def test_a_ticket_not_started_whose_parent_ended_long_ago_queues_by_rank(self) -> None:
        follow_up = self._waiting_follow_up(started=False, ended_ago=dt.timedelta(hours=2))

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert not self._seated(follow_up)

    def test_a_started_ticket_whose_parent_ended_long_ago_still_continues(self) -> None:
        follow_up = self._waiting_follow_up(started=True, ended_ago=dt.timedelta(hours=2))

        task_dispatch_mod.admit_waiting_tasks(at="queue drain")

        assert self._seated(follow_up)

    def test_a_follow_up_of_a_failed_task_is_not_a_continuation(self) -> None:
        self._fill(_BOUND)
        failed = self._row("coding", status=Task.Status.FAILED)
        retry = Task.objects.create(ticket=failed.ticket, session=failed.session, phase="coding", parent_task=failed)

        assert not self._seated(retry)


class TestASupersededFollowUpTakesNoSeat(_InFlightCase):
    def test_the_older_twin_is_retired_and_the_newer_one_takes_the_seat(self) -> None:
        self.lines["cgroup.memory.available"] = measured_line(3.0, 4.0)
        parent = self._running_planning()
        self._fill(_BOUND - 1)
        parent.complete_with_attempt(exit_code=0)
        older = self._follow_up_of(parent)
        newer = Task.objects.create(ticket=parent.ticket, session=parent.session, phase="coding", parent_task=parent)
        self.lines = pinned_capacity_inputs()

        seated = seat_continuations(agent_admission_verdict(), at="test", dispatch=lambda *_: True)

        older.refresh_from_db()
        assert older.status not in Task.Status.active()
        assert seated == [newer.pk]
        assert self._seated(newer)


class TestAFollowUpWithAJobAlreadyQueuedIsNotReported(_InFlightCase):
    def test_a_refused_dispatch_leaves_the_follow_up_out_of_the_seated_list(self) -> None:
        self.lines["cgroup.memory.available"] = measured_line(3.0, 4.0)
        parent = self._running_planning()
        self._fill(_BOUND - 1)
        parent.complete_with_attempt(exit_code=0)
        follow_up = self._follow_up_of(parent)
        self.lines = pinned_capacity_inputs()

        seated = seat_continuations(agent_admission_verdict(), at="test", dispatch=lambda *_: False)

        assert seated == []
        assert self._seated(follow_up)


class TestALoopLaneFollowUpSeatsThroughTheLoopLane(_InFlightCase):
    """A follow-up of a colleague's review is seated by the loop lane, never as the finished parent's continuation."""

    def _follow_up_of_a_finished_review(self, role: str) -> Task:
        ticket = Ticket.objects.create(role=role)
        parent = self._row("reviewing", ticket=ticket, status=Task.Status.COMPLETED)
        TaskAttempt.objects.create(task=parent, ended_at=timezone.now(), exit_code=0)
        return Task.objects.create(ticket=ticket, session=parent.session, phase="reviewing", parent_task=parent)

    def test_it_is_seated_at_once_by_the_loop_lane_beside_a_full_shared_bound(self) -> None:
        self._fill(_BOUND)

        follow_up = self._follow_up_of_a_finished_review(Ticket.Role.REVIEWER)

        assert self._seated(follow_up)
        assert self.runner.using.call_args.kwargs["queue_name"] == LOOP_LANE_TASK_QUEUE

    def test_control_the_same_follow_up_of_an_own_merge_request_continues(self) -> None:
        follow_up = self._follow_up_of_a_finished_review(Ticket.Role.AUTHOR)

        assert self._seated(follow_up)


class TestTheLiveSeatCap:
    def test_it_is_the_admission_seat_bound_capped_by_the_installed_slots(self) -> None:
        for slots, expected in ((12, 12), (EMERGENCY_SEAT_CAP + 10, EMERGENCY_SEAT_CAP), (None, 1), (0, 0)):
            with (
                patch.object(hooks, "capacity", lambda slots=slots: None if slots is None else RunPlaces(slots)),
                patch.object(measured_runtime, "_fresh_state", return_value=None),
            ):
                assert live_seat_cap() == expected
                assert live_seat_cap() <= seat_bound(slots)
