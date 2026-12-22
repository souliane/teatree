"""Run real queue workers while every shared loop slot is blocked."""

import datetime as dt
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree import task_queues
from teatree.core.models import Loop, Prompt, Session, Task, Ticket
from teatree.loops import deadlined_tick, timer_chains
from teatree.loops.enable_verdict import FleetAdmission
from teatree.loops.timer_reconciler import ensure_loop_timers
from teatree.loops.worker import LoopWorker, WorkerSeams
from teatree.task_queues import tasks_setting
from teatree.utils.run import TimeoutExpired

TASKS = tasks_setting()


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestEveryTimedSlotHeld:
    @pytest.mark.parametrize("timed_out", [False, True], ids=["blocked-slots", "stack-deadline"])
    def test_dispatch_claims_while_every_shared_slot_is_held(self, *, timed_out: bool) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        session = Session.objects.create(ticket=ticket, agent_id="fake-dispatch")
        task = Task.objects.create(ticket=ticket, session=session, phase="answering")
        blocked = [threading.Event(), threading.Event()]
        release = threading.Event()
        claimed = threading.Event()
        finished = [threading.Event(), threading.Event()]
        deadlines: list[float] = []
        names = ("held_slot_a", "held_slot_b")
        Loop.objects.all().delete()
        prompt = Prompt.objects.create(name="fake-loop", body="fake tick")
        for name in (*names, "dispatch"):
            Loop.objects.create(name=name, prompt=prompt, delay_seconds=60, enabled=True)

        killed: list[int] = []

        class BlockedProcess:
            def __init__(self, index: int) -> None:
                self.index = index
                self.pid = 90000 + index
                self.waited = False

            def wait(self, *, timeout: float) -> int:
                if self.waited:
                    finished[self.index].set()
                    return -9
                self.waited = True
                deadlines.append(timeout)
                blocked[self.index].set()
                assert release.wait(10)
                label = "fake-tick"
                raise TimeoutExpired(label, timeout)

        def fake_tick(name: str, *, deadline: float) -> dict:
            if name in names:
                index = names.index(name)
                if timed_out:
                    return deadlined_tick.run_deadlined_tick(name, deadline=deadline)
                deadlines.append(deadline)
                blocked[index].set()
                assert release.wait(10)
                finished[index].set()
                return {"timed_out": False, "returncode": 0}
            won = Task.objects.filter(pk=task.pk).claim_next_pending(claimed_by="fake-dispatch")
            assert won is not None
            claimed.set()
            return {"timed_out": False, "returncode": 0}

        seams = WorkerSeams(read_pressure=lambda: None, read_agent_queues=lambda: (), loops_executors=2)
        worker = LoopWorker(seams)
        with (
            override_settings(TASKS=TASKS),
            patch.object(timer_chains, "run_deadlined_tick", side_effect=fake_tick),
            patch.object(
                deadlined_tick,
                "spawn_session_leader",
                side_effect=lambda argv, **_: BlockedProcess(names.index(argv[-1])),
            ),
            patch.object(deadlined_tick, "_tick_pgid", side_effect=lambda proc: proc.pid),
            patch.object(deadlined_tick, "_killpg", side_effect=killed.append),
            patch.object(timer_chains, "fleet_admits_work", return_value=True),
            patch.object(timer_chains, "_loop_admitted", return_value=True),
            patch("teatree.core.managers.claim_admission_block_reason", return_value=""),
            patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value=""),
        ):
            for name in names:
                timer_chains.enqueue_loop_timer(name, run_after=timezone.now() - dt.timedelta(seconds=1))
            worker._match_pool_to(FleetAdmission.ADMITS)
            try:
                assert all(event.wait(5) for event in blocked), "both shared workers must be running blocked ticks"
                timer_chains.enqueue_loop_timer("dispatch", run_after=timezone.now() - dt.timedelta(seconds=1))
                assert claimed.wait(3), "dispatch waited behind the occupied shared loop pool"
                task.refresh_from_db()
                assert task.status == Task.Status.CLAIMED
                assert not any(event.is_set() for event in finished)
                assert deadlines == [300.0, 300.0]
            finally:
                release.set()
                survivors = worker._stop_pool()
                assert not survivors
            if timed_out:
                assert sorted(killed) == [90000, 90001]
                assert list(
                    Loop.objects.filter(name__in=names).values_list("consecutive_deadline_kills", flat=True)
                ) == [
                    1,
                    1,
                ]
                assert DBTaskResult.objects.filter(return_value__timed_out=True).count() == 2


class TestDispatchExecutorSlot:
    @pytest.mark.django_db
    @override_settings(TASKS=TASKS)
    def test_reconcile_moves_existing_dispatch_timer_without_changing_due_time(self) -> None:
        prompt = Prompt.objects.create(name="fake-dispatch-loop", body="fake tick")
        Loop.objects.all().delete()
        Loop.objects.create(name="dispatch", prompt=prompt, delay_seconds=60, enabled=True)
        due = timezone.now() - dt.timedelta(minutes=20)
        job = timer_chains.loop_timer.using(queue_name="loops", run_after=due).enqueue("dispatch")
        with patch("teatree.loops.timer_reconciler.timer_chain_loop_names", return_value={"dispatch"}):
            ensure_loop_timers()
        row = DBTaskResult.objects.get(pk=job.id)
        assert row.queue_name == task_queues.RESERVED_LOOPS_QUEUE
        assert row.run_after == due
        assert len(timer_chains.pending_loop_timers("dispatch")) == 1


def test_dispatch_resumes_while_old_shared_workers_are_still_retiring() -> None:
    built = []

    def make(queue: str, worker_id: str):
        executor = SimpleNamespace(queue=queue, running=True)
        built.append(executor)
        return executor

    def spawn(executor):
        return SimpleNamespace(
            is_alive=lambda: executor.queue == "loops" or executor.running,
            join=lambda timeout: None,
        )

    worker = LoopWorker(
        WorkerSeams(
            make_executor=make, spawn=spawn, read_pressure=lambda: None, read_agent_queues=lambda: (), loops_executors=2
        )
    )
    worker._match_pool_to(FleetAdmission.ADMITS)
    worker._match_pool_to(FleetAdmission.NONE)
    worker._match_pool_to(FleetAdmission.ADMITS)
    reserved = sum(executor.queue == task_queues.RESERVED_LOOPS_QUEUE and executor.running for executor in built)
    assert reserved == len(timer_chains.CONTROL_LOOP_NAMES)
    assert sum(executor.queue == "loops" for executor in built) == 2
