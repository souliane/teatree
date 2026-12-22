"""The teardown enqueue seam queues once per outstanding job, not once per call."""

from datetime import timedelta
from unittest.mock import patch

from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.models import Ticket
from teatree.core.tasks import STRANDED_JOB_GRACE_SECONDS, TeardownDispatch, execute_ship
from teatree.task_queues import tasks_setting
from tests.teatree_core.conftest import IMMEDIATE_BACKEND, record_confirmed_merge_for_test


class TestEnqueueTeardownBacklogDrain(TestCase):
    """The one-shot operational drain enqueues teardown for terminal tickets holding worktrees."""

    def _terminal_ticket_with_worktree(self, state: Ticket.State) -> Ticket:
        from teatree.core.models import Worktree

        ticket = Ticket.objects.create(overlay="test")
        ticket.state = state
        ticket.save(update_fields=["state"])
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="r", branch="b", extra={"worktree_path": "/tmp/wt"}
        )
        return ticket

    @override_settings(**IMMEDIATE_BACKEND)
    def test_enqueues_only_terminal_tickets_with_worktrees(self) -> None:
        merged = self._terminal_ticket_with_worktree(Ticket.State.MERGED)
        ignored = self._terminal_ticket_with_worktree(Ticket.State.IGNORED)
        # A terminal ticket with NO worktree: nothing to reap.
        Ticket.objects.create(overlay="test", state=Ticket.State.DELIVERED)
        # A non-terminal ticket with a worktree: not eligible.
        non_terminal = self._terminal_ticket_with_worktree(Ticket.State.REVIEW_REQUESTED)

        import teatree.core.tasks as tasks_mod

        with patch.object(tasks_mod, "execute_teardown") as teardown:
            enqueued = TeardownDispatch.drain_terminal_backlog()

        assert sorted(enqueued) == sorted([merged.pk, ignored.pk])
        assert non_terminal.pk not in enqueued
        assert teardown.enqueue.call_count == 2


DATABASE_BACKEND = {
    "TASKS": tasks_setting(),
}


@override_settings(**DATABASE_BACKEND)
class TestTeardownEnqueueIsIdempotentInSideEffects(TestCase):
    """The teardown enqueue seam mints once per outstanding job, not once per call.

    Every enqueue leaves a durable ``DBTaskResult`` row, and teardown is safe to
    repeat — so a caller that re-ran it at tick cadence converged the STATE while
    minting hundreds of thousands of rows for work that was already queued. Being
    idempotent in the end state is not the same as being idempotent in the side
    effects, and the row count is the side effect.

    Every direction is pinned separately, because the guard is as dangerous when it
    is too eager as when it is absent. READY, or RUNNING with a live worker, is a
    duplicate: the queued job will do exactly this work, so a second row buys
    nothing. FINISHED (SUCCESSFUL or FAILED) is not: the reaper refuses rather than
    raises when it leaves a worktree standing, so a job that already ran must never
    block the next genuine attempt. RUNNING past the stranded grace is not: nothing
    reaps a row whose worker was killed, so an unbounded RUNNING arm would let one
    crash permanently disable teardown, including the operator's escape hatch. And a
    different job for the same ticket is not: the sibling workers all take a single
    int arg, so only ``task_path`` separates them.

    Runs on the production ``DatabaseBackend`` rather than the suite's dummy: a
    backend that queues nothing leaves no outstanding row to deduplicate against,
    so the test would pass without proving anything.
    """

    @staticmethod
    def _terminal_ticket_with_worktree() -> Ticket:
        from teatree.core.models import Worktree

        ticket = Ticket.objects.create(overlay="test")
        ticket.state = Ticket.State.MERGED
        ticket.save(update_fields=["state"])
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="r", branch="b", extra={"worktree_path": "/tmp/wt"}
        )
        return ticket

    @staticmethod
    def _queued_rows(ticket: Ticket) -> int:
        from django_tasks_db.models import DBTaskResult

        return DBTaskResult.objects.filter(task_path=TeardownDispatch.TASK_PATH, args_kwargs__args=[ticket.pk]).count()

    @staticmethod
    def _settle(ticket: Ticket, status: str) -> None:
        """Finish the ticket's teardown row, as a real run does: RUNNING then terminal.

        ``started_at`` is stamped recent on purpose. A finished job carries the same
        fresh ``started_at`` a live one does, so a guard that aged the timestamp
        without also reading the status would call a just-SUCCEEDED job "in flight".
        Leaving ``started_at`` unset here would hide exactly that defect.
        """
        DBTaskResult.objects.filter(task_path=TeardownDispatch.TASK_PATH, args_kwargs__args=[ticket.pk]).update(
            status=status, started_at=timezone.now(), finished_at=timezone.now()
        )

    @staticmethod
    def _mark_running(ticket: Ticket, *, age_seconds: int) -> None:
        """Put the ticket's teardown row in RUNNING, started *age_seconds* ago.

        ``DBTaskResult`` stamps ``started_at`` in the same save that sets RUNNING, so
        a RUNNING row without one does not occur in production and the age is what
        distinguishes a live worker from a dead one.
        """
        from django.tasks import TaskResultStatus
        from django.utils import timezone
        from django_tasks_db.models import DBTaskResult

        DBTaskResult.objects.filter(task_path=TeardownDispatch.TASK_PATH, args_kwargs__args=[ticket.pk]).update(
            status=TaskResultStatus.RUNNING,
            started_at=timezone.now() - timedelta(seconds=age_seconds),
        )

    def test_repeated_drains_over_one_backlog_mint_one_job_per_ticket(self) -> None:
        ticket = self._terminal_ticket_with_worktree()

        for _ in range(25):
            TeardownDispatch.drain_terminal_backlog()

        assert self._queued_rows(ticket) == 1, (
            f"{self._queued_rows(ticket)} teardown jobs queued for one un-reaped worktree — "
            "the enqueue rate must be bounded by real work, not by how often the drain is run"
        )

    def test_the_drain_reports_only_the_tickets_it_actually_queued(self) -> None:
        ticket = self._terminal_ticket_with_worktree()

        first = TeardownDispatch.drain_terminal_backlog()
        second = TeardownDispatch.drain_terminal_backlog()

        assert first == [ticket.pk]
        assert second == [], "the drain claimed to queue a ticket whose teardown was already outstanding"

    def test_a_running_job_with_a_live_worker_is_a_duplicate(self) -> None:
        ticket = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._mark_running(ticket, age_seconds=5)

        TeardownDispatch.drain_terminal_backlog()

        assert self._queued_rows(ticket) == 1

    def test_a_running_job_stranded_past_the_grace_no_longer_blocks_teardown(self) -> None:
        # The guard must not be the reason teardown stops happening. A worker killed
        # mid-run (OOM, container restart) leaves its row RUNNING forever: retention
        # never deletes READY/RUNNING, and no reaper covers this task path. Without a
        # time bound that one row permanently disables BOTH the FSM receiver and the
        # operator drain — and the drain is the documented escape hatch for worktrees
        # that never got reaped, so it must survive a crashed worker.
        ticket = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._mark_running(ticket, age_seconds=STRANDED_JOB_GRACE_SECONDS + 60)

        assert ticket.pk in TeardownDispatch.drain_terminal_backlog(), (
            "a worker killed mid-teardown permanently suppressed every later attempt"
        )
        assert self._queued_rows(ticket) == 2

    def test_a_teardown_row_is_not_confused_with_another_job_for_the_same_ticket(self) -> None:
        # Every sibling worker (execute_ship, execute_provision, ...) has the identical
        # single-int-arg shape, so the args match on their own. Without the task_path
        # predicate an unrelated queued job for this ticket would read as "teardown is
        # already scheduled" and silently suppress the teardown.
        from teatree.core.tasks import execute_ship

        ticket = self._terminal_ticket_with_worktree()
        execute_ship.enqueue(ticket.pk)

        assert TeardownDispatch.outstanding_for(ticket.pk) is False
        assert ticket.pk in TeardownDispatch.drain_terminal_backlog()
        assert self._queued_rows(ticket) == 1

    def test_a_finished_job_never_blocks_the_next_attempt(self) -> None:
        # The failure direction the guard must not swallow: the reaper KEEPS a
        # worktree holding unsynced work and reports the refusal, so the job
        # finishes SUCCESSFUL with the worktree still standing. The seam's next call
        # (the FSM receiver's, or the drain's once its cool-down passes) is a genuine
        # second attempt, not a duplicate.
        for finished in (TaskResultStatus.SUCCESSFUL, TaskResultStatus.FAILED):
            ticket = self._terminal_ticket_with_worktree()
            TeardownDispatch.drain_terminal_backlog()
            self._settle(ticket, finished)

            assert TeardownDispatch.enqueue_once(ticket.pk), finished
            assert self._queued_rows(ticket) == 2, finished

    @staticmethod
    def _finish(
        ticket: Ticket,
        *,
        ago: timedelta,
        task_path: str = TeardownDispatch.TASK_PATH,
        status: str = TaskResultStatus.SUCCESSFUL,
    ) -> None:
        DBTaskResult.objects.filter(task_path=task_path, args_kwargs__args=[ticket.pk]).update(
            status=status, started_at=timezone.now() - ago, finished_at=timezone.now() - ago
        )

    def test_one_drain_queues_at_most_one_batch_and_the_next_takes_the_rest(self) -> None:
        limit = TeardownDispatch.DRAIN_BATCH_LIMIT
        tickets = [self._terminal_ticket_with_worktree() for _ in range(limit + 3)]

        first = TeardownDispatch.drain_terminal_backlog()
        second = TeardownDispatch.drain_terminal_backlog()

        assert len(first) == limit, "a backlog of terminal tickets flooded the shared queue in one pass"
        assert len(second) == 3, "the tickets already queued ate the next batch instead of making room for the rest"
        assert sorted(first + second) == sorted(ticket.pk for ticket in tickets)

    def test_a_teardown_that_just_finished_is_not_queued_again_until_the_cooldown_passes(self) -> None:
        ticket = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._finish(ticket, ago=timedelta(minutes=5))

        assert TeardownDispatch.drain_terminal_backlog() == [], "a refused teardown was re-run on the very next pass"

        self._finish(ticket, ago=TeardownDispatch.RETRY_COOLDOWN + timedelta(minutes=1))

        assert TeardownDispatch.drain_terminal_backlog() == [ticket.pk], "the cool-down never ended"

    def test_cooling_tickets_do_not_use_up_the_batch(self) -> None:
        cooling = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._finish(cooling, ago=timedelta(minutes=5))
        waiting = [self._terminal_ticket_with_worktree() for _ in range(TeardownDispatch.DRAIN_BATCH_LIMIT)]

        queued = TeardownDispatch.drain_terminal_backlog()

        assert sorted(queued) == sorted(ticket.pk for ticket in waiting)

    def test_under_disk_pressure_one_drain_takes_every_terminal_ticket_past_the_shorter_cooldown(self) -> None:
        tickets = [self._terminal_ticket_with_worktree() for _ in range(200)]
        TeardownDispatch.drain_terminal_backlog()
        for ticket in tickets[: TeardownDispatch.DRAIN_BATCH_LIMIT]:
            self._finish(ticket, ago=TeardownDispatch.PRESSURE_RETRY_COOLDOWN + timedelta(minutes=1))

        # The time budget has its own test; here the clock stands still so a slow database cannot spend it.
        with patch("teatree.core.tasks.time.monotonic", return_value=0.0):
            queued = TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True)

        assert sorted(queued) == sorted(ticket.pk for ticket in tickets), (
            "a full disk waited on the batch or the full cool-down"
        )

    def test_under_disk_pressure_a_teardown_that_just_finished_is_not_queued_again(self) -> None:
        just_finished = self._terminal_ticket_with_worktree()
        cooled = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._finish(just_finished, ago=timedelta(minutes=5))
        self._finish(cooled, ago=TeardownDispatch.PRESSURE_RETRY_COOLDOWN + timedelta(minutes=1))

        queued = TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True)

        assert queued == [cooled.pk], "a full disk re-ran a teardown that finished minutes ago"

    def test_under_disk_pressure_a_failed_teardown_waits_the_same_cool_down(self) -> None:
        just_failed = self._terminal_ticket_with_worktree()
        cooled = self._terminal_ticket_with_worktree()
        TeardownDispatch.drain_terminal_backlog()
        self._finish(just_failed, ago=timedelta(minutes=5), status=TaskResultStatus.FAILED)
        self._finish(cooled, ago=TeardownDispatch.PRESSURE_RETRY_COOLDOWN + timedelta(minutes=1))

        assert TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True) == [cooled.pk]

        cooled_off = TeardownDispatch.PRESSURE_RETRY_COOLDOWN + timedelta(minutes=1)
        self._finish(just_failed, ago=cooled_off, status=TaskResultStatus.FAILED)

        assert TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True) == [just_failed.pk]

    def test_under_disk_pressure_the_drain_stops_at_its_time_budget_and_the_next_pass_takes_the_rest(self) -> None:
        tickets = [self._terminal_ticket_with_worktree() for _ in range(200)]
        seconds = iter(range(10_000))

        with patch("teatree.core.tasks.time.monotonic", side_effect=lambda: next(seconds) / 10):
            first = TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True)
        with patch("teatree.core.tasks.time.monotonic", return_value=0.0):
            second = TeardownDispatch.drain_terminal_backlog(under_disk_pressure=True)

        assert 0 < len(first) < len(tickets), "the drain outran its budget, or queued nothing inside it"
        assert sorted(first + second) == sorted(ticket.pk for ticket in tickets)

    def test_another_jobs_recent_finish_does_not_cool_the_teardown(self) -> None:
        ticket = self._terminal_ticket_with_worktree()
        execute_ship.enqueue(ticket.pk)
        self._finish(ticket, ago=timedelta(minutes=5), task_path=execute_ship.module_path)

        assert TeardownDispatch.drain_terminal_backlog() == [ticket.pk]

    @staticmethod
    def _job_kwargs(ticket: Ticket) -> dict[str, object]:
        job = DBTaskResult.objects.get(task_path=TeardownDispatch.TASK_PATH, args_kwargs__args=[ticket.pk])
        return job.args_kwargs["kwargs"]

    def test_the_drain_queues_teardowns_that_keep_the_full_liveness_protection(self) -> None:
        ticket = self._terminal_ticket_with_worktree()

        TeardownDispatch.drain_terminal_backlog()

        assert self._job_kwargs(ticket) == {"fsm_terminal": False}

    def test_the_fsm_receivers_teardown_keeps_the_merge_carve_out(self) -> None:
        ticket = self._terminal_ticket_with_worktree()

        TeardownDispatch.enqueue_once(ticket.pk)

        assert self._job_kwargs(ticket) == {}

    def test_a_finished_row_that_names_no_ticket_does_not_stop_the_drain(self) -> None:
        ticket = self._terminal_ticket_with_worktree()
        DBTaskResult.objects.create(
            task_path=TeardownDispatch.TASK_PATH,
            status=TaskResultStatus.SUCCESSFUL,
            finished_at=timezone.now(),
            args_kwargs={"args": [], "kwargs": {}},
            backend_name="default",
            run_after=timezone.now(),
        )

        assert TeardownDispatch.drain_terminal_backlog() == [ticket.pk]

    def test_a_sibling_ticket_is_never_deduped_away(self) -> None:
        mine = self._terminal_ticket_with_worktree()
        theirs = self._terminal_ticket_with_worktree()

        TeardownDispatch.drain_terminal_backlog()
        TeardownDispatch.drain_terminal_backlog()

        assert self._queued_rows(mine) == 1
        assert self._queued_rows(theirs) == 1

    def test_the_operator_drain_does_not_duplicate_the_fsm_enqueue(self) -> None:
        # The FSM's on-commit enqueue and the operator drain are two callers of one
        # seam. A ticket the FSM already queued must not be queued again by a drain
        # that runs before the worker gets to it.
        from teatree.core.models import Worktree

        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        record_confirmed_merge_for_test(ticket)
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="r", branch="b", extra={"worktree_path": "/tmp/wt"}
        )
        with self.captureOnCommitCallbacks(execute=True):
            ticket.mark_merged()
            ticket.save()

        assert self._queued_rows(ticket) == 1
        assert TeardownDispatch.drain_terminal_backlog() == []
        assert self._queued_rows(ticket) == 1
