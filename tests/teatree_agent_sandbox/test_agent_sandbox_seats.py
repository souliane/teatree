"""A task is claimed only with a seat promised to it, and a push takes its seat through the same ledger."""

import re
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager
from datetime import timedelta
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox import dispatch
from teatree.agent_sandbox.eval_slot import seat as eval_seat
from teatree.agent_sandbox.job_placement import JobPlacement
from teatree.agent_sandbox.placement import (
    COORDINATOR_RUN_NUMBER,
    HOOK_SEAT_NUMBER,
    JOB_SEAT_NUMBER,
    LEASE_PREFIX,
    CaptureLimits,
    NoIdleSlotError,
    Seat,
    SeatPool,
    SeatWaitError,
)
from teatree.agents.evals_phase import run_evals
from teatree.core.admission import measured_runtime
from teatree.core.managers_admission import (
    ADMIN_COORDINATING_SEATS,
    ADMITTED_INFLIGHT_WINDOW,
    WORKER_SEATS,
    WORKER_SEATS_FROM,
)
from teatree.core.managers_task_claim import claim_when_admitted
from teatree.core.modelkit.loop_run_registry import DREAM_LOOP_NAME, LOOP_RUN_DUTIES, LOOP_RUN_KINDS, SHIP_LOOP_NAME
from teatree.core.modelkit.loop_runs import LOOP_RUN_KIND_ENV, loop_run_scope
from teatree.core.modelkit.phases import (
    ARCHITECTURAL_REVIEW_PHASE,
    BACKLOG_SWEEP_PHASE,
    COORDINATING_PHASE,
    EVALS_PHASE,
)
from teatree.core.models import EvalRunRecord, EvalVerdict, LoopLease, Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_claim import HEARTBEAT_MATCHED_LEASE_SECONDS
from teatree.core.tasks import execute_task
from teatree.deploy_roles import ROLE_SETTING
from teatree.loop.queue_drain import drain_ready_batch
from teatree.loops.dream.engine import DreamRunResult
from teatree.types import AskerLevel
from tests._control_plane import CONTROL_PLANE, enter_control_plane, measured_places
from tests._expedite_kit import expedite_rows
from tests._machine_probe import pinned_capacity_inputs
from tests.teatree_agents.test_evals_phase import _Child

OVERLAY = "t3-teatree"


def _task(number: int) -> Task:
    ticket = Ticket.objects.create(overlay=OVERLAY, issue_url=f"https://example.test/work_items/{number}")
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return Task.objects.create(ticket=ticket, session=session, phase="coding")


def _attempts(task: Task) -> int:
    return TaskAttempt.objects.filter(task=task).excluding_parks().count()


def _seated(monkeypatch: pytest.MonkeyPatch, count: int) -> Iterator[None]:
    measured_places(monkeypatch, count)
    with tempfile.TemporaryDirectory(prefix="seat") as scratch:
        for name, value in {
            **CONTROL_PLANE,
            "FACTORY_AGENT_BRIDGE_DIR": str(Path(scratch) / "bridge"),
            dispatch.RUNS_DIR_SETTING: str(Path(scratch) / "runs"),
        }.items():
            monkeypatch.setenv(name, value)
        yield


@pytest.fixture
def one_seat(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from _seated(monkeypatch, 1)


@pytest.fixture
def two_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from _seated(monkeypatch, 2)


@pytest.fixture
def three_seats(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from _seated(monkeypatch, WORKER_SEATS_FROM - 1)


@pytest.fixture
def four_seats(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from _seated(monkeypatch, WORKER_SEATS_FROM)


def _held_by_another() -> None:
    assert dispatch.SlotSeats.promise("push:0", lease_seconds=600)


@pytest.mark.usefixtures("one_seat")
class TestATaskIsClaimedOnlyWithASeat(TestCase):
    @pytest.fixture(autouse=True)
    def _patching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_with_every_seat_held_the_task_stays_pending_with_no_attempt(self) -> None:
        _held_by_another()
        task = _task(1)

        assert Task.objects.claim_next_pending(claimed_by="loop") is None

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert _attempts(task) == 0

    def test_with_one_seat_two_tasks_claim_one_and_the_second_waits_for_the_first_to_end(self) -> None:
        first, second = _task(1), _task(2)

        claimed = Task.objects.claim_next_pending(claimed_by="loop")
        assert claimed is not None
        assert claimed.pk == first.pk
        assert Task.objects.claim_next_pending(claimed_by="loop") is None
        second.refresh_from_db()
        assert second.status == Task.Status.PENDING
        assert _attempts(second) == 0

        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)

        again = Task.objects.claim_next_pending(claimed_by="loop")
        assert again is not None
        assert again.pk == second.pk

    def test_a_worker_job_leaves_the_task_pending_when_no_seat_is_free(self) -> None:
        _held_by_another()
        task = _task(1)

        result = execute_task.func(task.pk, "coding")

        assert "no idle sandbox slot" in result["skipped"]
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert _attempts(task) == 0

    def test_outside_the_control_plane_the_claim_asks_for_no_seat(self) -> None:
        _held_by_another()
        self.monkeypatch.delenv(ROLE_SETTING)
        task = _task(1)

        claimed = Task.objects.claim_next_pending(claimed_by="loop")

        assert claimed is not None
        assert claimed.pk == task.pk


@pytest.mark.usefixtures("one_seat")
class TestASeatIsHeldUntilItsHolderEnds(TestCase):
    @pytest.fixture(autouse=True)
    def _patching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_a_hold_is_released_when_the_work_inside_it_raises(self) -> None:
        def hooks_die() -> None:
            with dispatch.SlotSeats.held("push:1", lease_seconds=60):
                msg = "the hooks died"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="the hooks died"):
            hooks_die()

        assert not LoopLease.objects.filter(name__startswith=dispatch.LEASE_PREFIX).exclude(owner="").exists()

    def test_a_second_hold_waits_for_the_first_and_then_names_the_missing_slot(self) -> None:
        self.monkeypatch.setattr(dispatch, "IDLE_POLL_SECONDS", 0.01)
        with (
            dispatch.SlotSeats.held("push:1", lease_seconds=60),
            pytest.raises(NoIdleSlotError, match="no idle sandbox slot"),
            dispatch.SlotSeats.held("push:2", lease_seconds=60, wait_seconds=0.05),
        ):
            pass

    def test_a_hold_frees_the_seat_when_its_lease_deadline_passes_though_nobody_released_it(self) -> None:
        taken = timezone.now()
        with dispatch.SlotSeats.held("push:1", lease_seconds=60):
            self.monkeypatch.setattr(timezone, "now", lambda: taken + timedelta(seconds=61))

            with dispatch.SlotSeats.held("push:2", lease_seconds=60):
                assert LoopLease.objects.filter(owner="push:2").exists()

    def test_the_seat_of_a_task_whose_worker_died_is_free_once_its_lease_lapsed(self) -> None:
        task = _task(1)
        assert Task.objects.claim_next_pending(claimed_by="loop") is not None
        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))

        with dispatch.SlotSeats.held("push:1", lease_seconds=60):
            assert LoopLease.objects.filter(owner="push:1").exists()

    def test_the_seat_of_a_task_with_a_live_lease_is_not_free(self) -> None:
        self.monkeypatch.setattr(dispatch, "IDLE_POLL_SECONDS", 0.01)
        _task(1)
        assert Task.objects.claim_next_pending(claimed_by="loop") is not None

        with (
            pytest.raises(NoIdleSlotError, match="no idle sandbox slot"),
            dispatch.SlotSeats.held("push:1", lease_seconds=60, wait_seconds=0.05),
        ):
            pass

    def test_a_seat_of_a_task_that_is_no_longer_claimed_is_free_without_anyone_releasing_it(self) -> None:
        task = _task(1)
        assert Task.objects.claim_next_pending(claimed_by="loop") is not None
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING)

        with dispatch.SlotSeats.held("push:1", lease_seconds=60):
            assert LoopLease.objects.filter(owner="push:1").exists()

    def test_a_push_that_already_holds_a_seat_takes_no_second_one(self) -> None:
        pool_waits: list[float] = []
        self.monkeypatch.setattr(
            JobPlacement,
            "capture",
            lambda _self, *_args, limits, **_kwargs: pool_waits.append(limits.wait_seconds) or (0, "ok"),
        )

        with dispatch.SlotSeats.held("task:1", lease_seconds=60):
            status, _ = dispatch.SlotSeats.capture(
                ["shell", "-c", "true"], cwd=Path.cwd(), limits=CaptureLimits(wait_seconds=0.05)
            )

        assert status == 0
        assert pool_waits == [0.05]


def _claimed(number: int) -> Task:
    task = _task(number)
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + timedelta(hours=1)
    )
    return task


def _promised(task: Task) -> bool:
    return dispatch.SlotSeats.promise(f"{dispatch.TASK_OWNER}{task.pk}", lease_seconds=600)


class TestTheGovernorSizesLeases(TestCase):
    @pytest.fixture(autouse=True)
    def _worker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        for kind in ("AGENT", "LARGE", "JOB"):
            monkeypatch.setenv(f"FACTORY_{kind}_MAX_RUNS", "1")
        self.decision = {"count": 3, "reason": "headroom"}
        monkeypatch.setattr("teatree.core.admission.measured_runtime._fresh_state", lambda now: self.decision)

    def test_a_fresh_measurement_resizes_each_kind_of_run_without_a_restart(self) -> None:
        for count in (3, 5, 1):
            self.decision["count"] = count
            for pool in (SeatPool.RUNS, SeatPool.LARGE, SeatPool.JOBS):
                assert len(pool.lease_names()) == count

    def test_a_live_high_numbered_lease_still_counts_after_a_contraction(self) -> None:
        high = f"{LEASE_PREFIX}3"
        assert LoopLease.objects.acquire(high, owner="hold:high", lease_seconds=600)
        self.decision["count"] = 1

        assert not dispatch.SlotSeats.has_room()
        assert dispatch.SlotSeats.promise("hold:high", lease_seconds=600)
        assert not dispatch.SlotSeats.promise("hold:other", lease_seconds=600)
        assert dispatch.SlotSeats.holders([high]) == {high: "hold:high"}
        dispatch.SlotSeats.release("hold:high")
        assert dispatch.SlotSeats.has_room()

    def test_a_job_held_above_the_smaller_count_still_occupies_a_place(self) -> None:
        assert LoopLease.objects.acquire(_job_seat(3), owner="hold:busy", lease_seconds=600)
        self.decision["count"] = 1

        for pool in (SeatPool.JOBS, SeatPool.JOBS_BESIDE_HOOKS):
            assert not dispatch.SlotSeats.promise("hold:waiting", lease_seconds=600, pool=pool)
        assert dispatch.SlotSeats.promise("hold:busy", lease_seconds=600, pool=SeatPool.JOBS)
        assert not dispatch.SlotSeats.promise("hold:busy", lease_seconds=600, pool=SeatPool.LARGE)
        assert dispatch.SlotSeats.promise("hold:ordinary", lease_seconds=600)

    def test_a_smaller_decision_cannot_turn_a_non_hook_job_into_the_reserved_hook(self) -> None:
        normal = SeatPool.JOBS_BESIDE_HOOKS
        assert dispatch.SlotSeats.promise("hold:first", lease_seconds=600, pool=normal)
        assert dispatch.SlotSeats.promise("hold:second", lease_seconds=600, pool=normal)
        dispatch.SlotSeats.release("hold:first")
        self.decision["count"] = 2
        assert not dispatch.SlotSeats.promise("hold:third", lease_seconds=600, pool=normal)
        with _job_held("hold:hooks"):
            assert not dispatch.SlotSeats.promise("hold:third", lease_seconds=600, pool=normal)
            dispatch.SlotSeats.release("hold:second")
            assert dispatch.SlotSeats.promise("hold:third", lease_seconds=600, pool=normal)

    def test_a_measured_peril_only_waits_for_a_hook_place(self) -> None:
        self.decision["reason"] = "peril: cpu.full"
        with pytest.raises(SeatWaitError), _job_held("hold:hooks"):
            pass

    def test_a_claim_does_not_combine_a_stale_allowance_with_the_count_from_a_peril(self) -> None:
        self.decision["count"] = 1
        with (
            _job_held("hold:hooks"),
            patch(
                "teatree.core.admission.measured_runtime._fresh_state",
                side_effect=[None, {"count": 2, "reason": "peril: cpu.full"}],
            ) as snapshot,
        ):
            assert not dispatch.SlotSeats.promise("hold:more", lease_seconds=600, pool=SeatPool.JOBS)
            snapshot.assert_called_once()

    def test_a_smaller_decision_keeps_the_last_task_place_for_admitted_expedited_work(self) -> None:
        self.decision["count"] = 5
        first, second, queued, expedited = [_task(number) for number in range(1, 5)]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        Task.objects.filter(pk__in=[queued.pk, expedited.pk]).update(admitted_at=timezone.now())
        assert _claimed_with_its_place(first) == ""
        assert _claimed_with_its_place(second) == ""
        self.decision["count"] = 4

        assert "no idle sandbox slot" in _claimed_with_its_place(queued)
        assert _claimed_with_its_place(expedited) == ""

    def test_a_stale_ordinary_admission_cannot_claim_before_an_expedited_ticket_can_book(self) -> None:
        self.decision["count"] = 5
        first, second, queued = [_task(number) for number in range(1, 4)]
        Task.objects.filter(pk=queued.pk).update(admitted_at=timezone.now())
        assert _claimed_with_its_place(first) == ""
        assert _claimed_with_its_place(second) == ""
        self.decision["count"] = 4
        expedited = _task(4)
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        Task.objects.filter(pk=expedited.pk).update(admitted_at=None)

        assert "no idle sandbox slot" in _claimed_with_its_place(queued)

    def test_a_peril_stops_new_promises_but_does_not_revoke_a_live_lease(self) -> None:
        assert dispatch.SlotSeats.promise("hold:active", lease_seconds=600)
        self.decision["reason"] = "peril: cpu.full"
        assert dispatch.SlotSeats.promise("hold:active", lease_seconds=600)
        for pool in (SeatPool.LARGE, SeatPool.JOBS, SeatPool.RUNS):
            assert not dispatch.SlotSeats.promise("hold:next", lease_seconds=600, pool=pool)

    def test_an_ordinary_run_and_a_large_run_compete_for_the_last_measured_place(self) -> None:
        self.decision["count"] = 1
        assert dispatch.SlotSeats.promise("hold:ordinary", lease_seconds=600)
        assert not dispatch.SlotSeats.promise("hold:large", lease_seconds=600, pool=SeatPool.LARGE)
        dispatch.SlotSeats.release("hold:ordinary")
        assert dispatch.SlotSeats.promise("hold:large", lease_seconds=600, pool=SeatPool.LARGE)
        assert not dispatch.SlotSeats.has_room()


def _full_task_pool() -> list[Task]:
    tasks = [_claimed(number) for number in range(1, WORKER_SEATS_FROM)]
    expedite_rows(Ticket.objects.filter(pk=tasks[-1].ticket_id))
    return tasks


@pytest.mark.usefixtures("four_seats")
class TestTasksLeaveASeatForTheWorkersOwnWork(TestCase):
    def test_tasks_fill_every_seat_but_the_workers_and_a_push_still_gets_its_hooks_run(self) -> None:
        tasks = [*_full_task_pool(), _claimed(WORKER_SEATS_FROM)]

        seated = [_promised(task) for task in tasks]

        for_tasks = WORKER_SEATS_FROM - WORKER_SEATS
        assert seated == [True] * for_tasks + [False] * WORKER_SEATS
        with dispatch.SlotSeats.held("hold:push", lease_seconds=60):
            assert LoopLease.objects.filter(owner="hold:push").exists()

    def test_a_task_is_not_claimed_onto_the_workers_seat(self) -> None:
        for number in range(WORKER_SEATS_FROM - WORKER_SEATS):
            assert dispatch.SlotSeats.promise(f"push:{number}", lease_seconds=600)
        task = _task(1)

        assert Task.objects.claim_next_pending(claimed_by="loop") is None

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_control_a_task_is_claimed_while_a_seat_beyond_the_workers_is_free(self) -> None:
        for number in range(WORKER_SEATS_FROM - WORKER_SEATS - 1):
            assert dispatch.SlotSeats.promise(f"push:{number}", lease_seconds=600)
        task = _task(1)

        claimed = Task.objects.claim_next_pending(claimed_by="loop")

        assert claimed is not None
        assert claimed.pk == task.pk

    def test_a_seated_task_keeps_its_seat_while_only_the_workers_seat_is_free(self) -> None:
        tasks = _full_task_pool()
        assert all(_promised(task) for task in tasks)

        assert all(_promised(task) for task in tasks)

    def test_the_worker_takes_every_seat_when_no_task_holds_one(self) -> None:
        owners = [f"hold:{number}" for number in range(WORKER_SEATS_FROM)]

        assert all(dispatch.SlotSeats.promise(owner, lease_seconds=600) for owner in owners)

    def test_a_run_has_room_only_while_a_seat_beyond_the_workers_is_free(self) -> None:
        tasks = _full_task_pool()
        rooms = []
        for task in tasks:
            rooms.append(dispatch.SlotSeats.has_room())
            assert _promised(task)

        assert rooms == [True] * len(tasks)
        assert not dispatch.SlotSeats.has_room()

    def test_a_hold_that_found_every_seat_held_stops_as_a_seat_wait(self) -> None:
        for number in range(WORKER_SEATS_FROM):
            assert dispatch.SlotSeats.promise(f"hold:{number}", lease_seconds=600)

        with (
            pytest.raises(SeatWaitError, match="no idle sandbox slot"),
            dispatch.SlotSeats.held("hold:late", lease_seconds=60, wait_seconds=0.0),
        ):
            pass


@pytest.mark.usefixtures("three_seats")
class TestAWorkerWithFewSeatsKeepsNoneBack(TestCase):
    def test_with_three_seats_tasks_take_all_three(self) -> None:
        tasks = _full_task_pool()

        assert [_promised(task) for task in tasks] == [True] * len(tasks)
        assert not dispatch.SlotSeats.has_room()


@pytest.mark.usefixtures("one_seat")
class TestAWorkerWaitingForHeadroom(TestCase):
    @pytest.fixture(autouse=True)
    def _patching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_a_hold_stops_as_a_seat_wait(self) -> None:
        measured_places(self.monkeypatch, 0)

        with pytest.raises(SeatWaitError), dispatch.SlotSeats.held("hold:1", lease_seconds=60):
            pass


#: A Kubernetes label value: the Job carries a seat's number as its lease label.
LABEL_VALUE = re.compile(r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?")
JOB_SEAT = f"{LEASE_PREFIX}{HOOK_SEAT_NUMBER}1"


def _job_held(owner: str, pool: SeatPool = SeatPool.JOBS) -> AbstractContextManager[None]:
    return dispatch.SlotSeats.held(owner, lease_seconds=60, pool=pool)


def _job_seat(index: int, pool: SeatPool = SeatPool.JOBS) -> str:
    number = HOOK_SEAT_NUMBER if pool is SeatPool.JOBS else JOB_SEAT_NUMBER
    return f"{LEASE_PREFIX}{number}{index}"


@pytest.mark.usefixtures("one_seat")
class TestTheWorkersOwnJobsHaveSeatsNoAgentRunTakes(TestCase):
    @pytest.fixture(autouse=True)
    def _patching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_a_job_is_seated_while_a_task_holds_every_agent_seat(self) -> None:
        assert _promised(_claimed(1))

        with _job_held("hold:hooks"):
            assert LoopLease.objects.filter(name=JOB_SEAT, owner="hold:hooks").exists()

    def test_a_job_waits_for_a_job_seat_and_never_takes_a_free_agent_seat(self) -> None:
        with _job_held("hold:first"):
            with pytest.raises(SeatWaitError, match="no idle sandbox slot"), _job_held("hold:second"):
                pass
            assert not LoopLease.objects.filter(name=f"{LEASE_PREFIX}1").exclude(owner="").exists()

    def test_a_task_is_never_seated_on_a_jobs_seat(self) -> None:
        assert _promised(_claimed(1))

        assert not _promised(_claimed(2))
        assert not LoopLease.objects.filter(name=JOB_SEAT).exclude(owner="").exists()

    def test_a_zero_decision_starts_no_job(self) -> None:
        measured_places(self.monkeypatch, 0)
        with pytest.raises(SeatWaitError), _job_held("hold:hooks"):
            pass

    def test_a_job_seats_number_is_a_label_the_cluster_accepts(self) -> None:
        assert LABEL_VALUE.fullmatch(Seat(JOB_SEAT, "hold:hooks", 60).number)


@pytest.mark.parametrize(
    ("count", "pool", "seats"),
    [
        ("2", SeatPool.JOBS, [2, 1]),
        ("2", SeatPool.JOBS_BESIDE_HOOKS, [1]),
        ("1", SeatPool.JOBS, [1]),
        ("1", SeatPool.JOBS_BESIDE_HOOKS, [1]),
        ("3", SeatPool.JOBS, [3, 2, 1]),
        ("3", SeatPool.JOBS_BESIDE_HOOKS, [1, 2]),
        ("0", SeatPool.JOBS, []),
        ("0", SeatPool.JOBS_BESIDE_HOOKS, []),
    ],
    ids=[
        "two-hooks",
        "two-other-jobs",
        "one-hooks",
        "one-other-jobs",
        "three-hooks",
        "three-other-jobs",
        "none-hooks",
        "none-other-jobs",
    ],
)
def test_hooks_may_take_every_job_seat_and_other_jobs_all_but_one_when_there_are_several(
    count: str, pool: SeatPool, seats: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    enter_control_plane(monkeypatch)
    measured_places(monkeypatch, int(count))

    assert pool.eligible(pool.lease_names()) == [_job_seat(index, pool) for index in seats]


@pytest.mark.usefixtures("two_runs")
class TestHooksAlwaysFindAJobSeat(TestCase):
    @pytest.fixture(autouse=True)
    def _patching(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def test_another_job_waits_while_hooks_take_the_seat_kept_for_them(self) -> None:
        with _job_held("hold:quality", SeatPool.JOBS_BESIDE_HOOKS):
            with pytest.raises(SeatWaitError), _job_held("hold:checkout", SeatPool.JOBS_BESIDE_HOOKS):
                pass
            with _job_held("hold:hooks"):
                assert LoopLease.objects.filter(name=_job_seat(2), owner="hold:hooks").exists()

    def test_hooks_leave_the_shared_seat_to_another_job(self) -> None:
        with _job_held("hold:hooks"), _job_held("hold:quality", SeatPool.JOBS_BESIDE_HOOKS):
            assert LoopLease.objects.filter(
                name=_job_seat(1, SeatPool.JOBS_BESIDE_HOOKS), owner="hold:quality"
            ).exists()

    def test_with_one_job_seat_hooks_wait_behind_another_job(self) -> None:
        measured_places(self.monkeypatch, 1)

        with (
            _job_held("hold:quality", SeatPool.JOBS_BESIDE_HOOKS),
            pytest.raises(SeatWaitError),
            _job_held("hold:hooks"),
        ):
            pass


COORDINATOR_PLACE = f"{LEASE_PREFIX}{COORDINATOR_RUN_NUMBER}1"


def _coordinating(level: AskerLevel = AskerLevel.ADMIN, *, claimed: bool = True) -> Task:
    ticket = Ticket.objects.create(overlay=OVERLAY, issue_url=f"https://example.test/work_items/{level}")
    session = Session.objects.create(ticket=ticket, agent_id=COORDINATING_PHASE)
    task = Task.objects.create(
        ticket=ticket, session=session, phase=COORDINATING_PHASE, slack_origin={"asker_level": level}
    )
    if claimed:
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + timedelta(hours=1)
        )
    return task


def _promised_its_place(task: Task) -> bool:
    owner = f"{dispatch.TASK_OWNER}{task.pk}"
    return dispatch.SlotSeats.promise(owner, lease_seconds=600, pool=dispatch.SlotSeats.pool_of(task))


@pytest.mark.usefixtures("one_seat")
class TestTheCoordinatorRunsOnAPlaceOfItsOwn(TestCase):
    def test_the_coordinator_is_seated_while_ticket_runs_hold_every_run(self) -> None:
        assert _promised(_claimed(1))
        coordinator = _coordinating()

        assert _promised_its_place(coordinator)
        assert LoopLease.objects.filter(name=COORDINATOR_PLACE, owner=f"{dispatch.TASK_OWNER}{coordinator.pk}").exists()

    def test_a_ticket_run_never_takes_the_coordinators_place_and_never_waits_for_it(self) -> None:
        assert _promised_its_place(_coordinating())

        assert _promised(_claimed(1))
        assert not _promised(_claimed(2))
        assert LoopLease.objects.filter(owner__startswith=dispatch.TASK_OWNER).exclude(owner="").count() == 2

    def test_only_the_admins_coordinator_takes_it_and_a_colleagues_conversation_takes_a_run(self) -> None:
        tasks = (_coordinating(), _coordinating(AskerLevel.COLLEAGUE), _claimed(1))

        assert [dispatch.SlotSeats.pool_of(task) for task in tasks] == [
            SeatPool.COORDINATOR,
            SeatPool.RUNS,
            SeatPool.RUNS,
        ]

    def test_its_number_is_a_label_the_cluster_accepts(self) -> None:
        assert LABEL_VALUE.fullmatch(Seat(COORDINATOR_PLACE, "task:1", 60).number)


@pytest.mark.parametrize(
    ("cluster", "runs", "places"),
    [
        (True, "4", ADMIN_COORDINATING_SEATS),
        (True, "0", ADMIN_COORDINATING_SEATS),
        (True, None, ADMIN_COORDINATING_SEATS),
        (False, "4", 0),
    ],
    ids=["runs-in-pods", "no-agent-runs", "run-limit-unset", "outside-the-control-plane"],
)
def test_the_coordinators_place_exists_wherever_runs_are_placed_and_no_run_limit_counts_it(
    *, cluster: bool, runs: str | None, places: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    if cluster:
        enter_control_plane(monkeypatch)
    if runs is not None:
        measured_places(monkeypatch, int(runs))
    else:
        monkeypatch.setattr("teatree.core.admission.measured_runtime._fresh_state", lambda now: None)

    assert SeatPool.COORDINATOR.lease_names() == [
        f"{LEASE_PREFIX}{COORDINATOR_RUN_NUMBER}{n}" for n in range(1, places + 1)
    ]
    assert len(SeatPool.RUNS.lease_names()) == int(runs or 1) * cluster


def _owner(task: Task) -> str:
    return f"{dispatch.TASK_OWNER}{task.pk}"


def _claimed_with_its_place(task: Task) -> str:
    return claim_when_admitted(
        partial(task.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS), task=task
    )


def _place_holders() -> dict[str, str]:
    return dict(LoopLease.objects.filter(name__startswith=LEASE_PREFIX).exclude(owner="").values_list("name", "owner"))


def _review() -> Task:
    ticket = Ticket.objects.create(overlay=OVERLAY, role=Ticket.Role.REVIEWER)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")


def _periodic(phase: str, *, loop_duty: str = "") -> Task:
    ticket = Ticket.objects.create(overlay=OVERLAY)
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase, loop_duty=loop_duty
    )


@pytest.mark.usefixtures("two_runs")
class TestPeriodicRunsHaveTheirOwnPlaces(TestCase):
    def test_a_worker_job_keeps_its_job_place_inside_a_loop_turn(self) -> None:
        owner = "hold:hook"
        with loop_run_scope(DREAM_LOOP_NAME), dispatch.SlotSeats.held(owner, lease_seconds=60, pool=SeatPool.JOBS):
            held = _place_holders()
            assert list(held.values()) == [owner]
            assert set(held) <= set(SeatPool.JOBS.lease_names())

    def test_an_explicit_unknown_kind_cannot_fall_back_to_a_ticket_place(self) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv(LOOP_RUN_KIND_ENV, "unknown-duty")
            with pytest.raises(NoIdleSlotError), dispatch.SlotSeats.spawn(0):
                pytest.fail("unknown duty acquired a work place")
        assert not _place_holders()

    def test_a_direct_dream_turn_cannot_book_through_recorded_peril(self) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv(LOOP_RUN_KIND_ENV, DREAM_LOOP_NAME)
            monkeypatch.setattr(
                measured_runtime,
                "_fresh_state",
                lambda now: {
                    "count": 2,
                    "decided_at": now,
                    "reason": "peril: memory",
                    "peril_at": now,
                    "inputs": pinned_capacity_inputs(),
                },
            )
            with pytest.raises(NoIdleSlotError), dispatch.SlotSeats.spawn(0):
                pytest.fail("the turn acquired a place during peril")
        assert not _place_holders()

    def test_sweep_and_architectural_review_start_while_ticket_and_review_places_are_full(self) -> None:
        ticket, review = _task(1), _review()
        assert [_claimed_with_its_place(task) for task in (review, ticket)] == ["", ""]
        sweep, architecture = _periodic(BACKLOG_SWEEP_PHASE), _periodic(ARCHITECTURAL_REVIEW_PHASE)

        assert [_claimed_with_its_place(task) for task in (sweep, architecture)] == ["", ""]
        assert _claimed_with_its_place(_coordinating(claimed=False)) == ""
        assert len(_place_holders()) == 5

    def test_a_second_sweep_waits_for_the_sweep_only(self) -> None:
        first, second = _periodic(BACKLOG_SWEEP_PHASE), _periodic(BACKLOG_SWEEP_PHASE)
        assert _claimed_with_its_place(first) == ""

        assert "no idle sandbox slot" in _claimed_with_its_place(second)
        assert _claimed_with_its_place(_task(1)) == ""
        first.refresh_from_db()
        first.complete_with_attempt()
        assert _claimed_with_its_place(second) == ""

    def test_a_scheduled_eval_can_take_a_place_alongside_full_ticket_and_review_places(self) -> None:
        assert [_claimed_with_its_place(task) for task in (_review(), _task(1))] == ["", ""]

        def start_child(argv: list[str], *, env: dict[str, str], stdio: tuple[int, int, int]) -> _Child:
            with patch.dict("os.environ", env), eval_seat(60):
                assert len(_place_holders()) == 3
            recorded = EvalRunRecord.objects.create(suite=env[EvalRunRecord.RECORD_SUITE_ENV])
            recorded.record_scenario(scenario_name="alpha", verdict=EvalVerdict.PASS)
            return _Child(lambda: None)

        with (
            patch("teatree.agent_sandbox.eval_slot.DEFAULT_WAIT_SECONDS", 0),
            patch("teatree.agents.evals_phase.current_generation", return_value=""),
            patch("teatree.agents.evals_phase.notify_user_outcome"),
            patch("teatree.agents.evals_phase.run_allowed_to_fail", return_value=CompletedProcess([], 0, "alpha", "")),
            patch("teatree.agents.evals_phase.spawn_session_leader", side_effect=start_child),
        ):
            assert "1 passed" in run_evals(_periodic(EVALS_PHASE))

    def test_memory_consolidation_takes_its_own_place_while_ticket_and_review_places_are_full(self) -> None:
        assert [_claimed_with_its_place(task) for task in (_review(), _task(1))] == ["", ""]
        observed: list[int] = []

        def consolidate(**_: object) -> DreamRunResult:
            with dispatch.SlotSeats.spawn(0):
                observed.append(len(_place_holders()))
            return DreamRunResult(0, 0, dry_run=True)

        with patch("teatree.loops.dream.engine.run_consolidation", side_effect=consolidate):
            call_command("dream", "run", "--dry-run")
        assert observed == [3]

    def test_ticket_and_coordinator_start_with_every_loop_place_busy(self) -> None:
        for duty in LOOP_RUN_DUTIES.values():
            if duty.phases and EVALS_PHASE not in duty.phases:
                assert _claimed_with_its_place(_periodic(duty.phases[0])) == ""
        assert _claimed_with_its_place(_periodic("planning", loop_duty=SHIP_LOOP_NAME)) == ""

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv(LOOP_RUN_KIND_ENV, DREAM_LOOP_NAME)
            with dispatch.SlotSeats.spawn(0):
                monkeypatch.setenv(LOOP_RUN_KIND_ENV, EVALS_PHASE)
                with eval_seat(60):
                    assert len(_place_holders()) == len(LOOP_RUN_KINDS)
                    assert _claimed_with_its_place(_task(1)) == ""
                    assert _claimed_with_its_place(_coordinating(claimed=False)) == ""


@pytest.mark.usefixtures("two_runs")
class TestWithTwoRunsTheCoordinatorAndTwoTicketRunsRunAtOnce(TestCase):
    def test_the_coordinator_takes_its_own_place_and_both_ticket_runs_still_start(self) -> None:
        coordinator, first, second = _coordinating(claimed=False), _task(1), _task(2)

        assert [_claimed_with_its_place(task) for task in (coordinator, first, second)] == ["", "", ""]

        assert _place_holders() == {
            COORDINATOR_PLACE: _owner(coordinator),
            f"{LEASE_PREFIX}1": _owner(first),
            f"{LEASE_PREFIX}2": _owner(second),
        }
        assert "no idle sandbox slot" in _claimed_with_its_place(_task(3))


@pytest.mark.usefixtures("two_runs")
class TestAFreedRunPlaceGoesToAWaitingReviewBeforeTicketWork(TestCase):
    def setUp(self) -> None:
        self.first, self.second = _task(1), _task(2)
        assert [_claimed_with_its_place(task) for task in (self.first, self.second)] == ["", ""]

    def _first_run_ends(self) -> None:
        self.first.refresh_from_db()
        self.first.complete_with_attempt()

    def test_a_review_arriving_while_two_ticket_runs_hold_both_places_starts_at_the_next_free_one(self) -> None:
        review = _review()
        assert drain_ready_batch(max_jobs=1) == 1
        assert "no idle sandbox slot" in TaskAttempt.objects.filter(task=review).latest("pk").error
        queued = _task(4)

        self._first_run_ends()

        assert "no idle sandbox slot" in _claimed_with_its_place(queued)
        assert _claimed_with_its_place(review) == ""
        assert _place_holders()[f"{LEASE_PREFIX}1"] == _owner(review)

    def test_control_ticket_work_takes_the_freed_place_when_no_review_waits(self) -> None:
        queued = _task(4)

        self._first_run_ends()

        assert _claimed_with_its_place(queued) == ""

    def test_a_review_whose_admission_lapsed_holds_no_place_back(self) -> None:
        review, queued = _review(), _task(4)
        self._first_run_ends()
        Task.objects.filter(pk=review.pk).update(admitted_at=timezone.now() - ADMITTED_INFLIGHT_WINDOW)

        assert _claimed_with_its_place(queued) == ""

    def test_a_review_never_waits_behind_another_review(self) -> None:
        _review()
        later = _review()

        self._first_run_ends()

        assert _claimed_with_its_place(later) == ""

    def test_a_colleagues_conversation_never_waits_behind_a_review(self) -> None:
        _review()
        conversation = _coordinating(AskerLevel.COLLEAGUE, claimed=False)

        self._first_run_ends()

        assert _claimed_with_its_place(conversation) == ""
