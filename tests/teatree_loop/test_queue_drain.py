"""Tick-driven drain + stale-job expiry for the django-tasks DB queue.

The queue only advances when something drains it; the loop is
tick-driven and session-bound, so the drain rides the tick. These tests use
real ``DBTaskResult`` rows on the ``DatabaseBackend`` (the production backend)
and only fake the worker-singleton probe — the drain, the expiry, and the
django-tasks claim/run/finish path are all real.

Critically, none of these tests start a live ``db_worker``: the drain runs
in-process against the ephemeral test DB, never the canonical queue.
"""

import datetime as dt
import io
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.tasks import TaskResult, TaskResultStatus, signals
from django.test import override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.admission_priority import (
    ADMISSION_ORDER,
    ADMISSION_SCORE_ALIAS,
    admission_claim_order,
    admission_priority_annotations,
)
from teatree.core.models import Loop, LoopLease, PullRequest, Session, Task, Ticket
from teatree.core.tasks import execute_task, refresh_followup_snapshot
from teatree.loop.queue_drain import (
    drain_ready_batch,
    expire_stale_default_jobs,
    expire_stale_headless_jobs,
    expire_stale_ready_jobs,
    expire_then_drain,
    ready_headless_depth,
    stale_threshold_hours,
)
from teatree.task_queues import HEADLESS_TASK_QUEUES, PERIODIC_TASK_QUEUE, tasks_setting
from tests._expedite_kit import due_today
from tests._row_lock import row_locked_by_another_session

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

# QUEUES mirrors the real ``settings.TASKS`` (every queue in ``TASK_QUEUES``): the fixture
# only swaps Immediate→Database, it must not narrow the queue set. django-tasks
# validates ``queue_name`` at Task-CREATION time (``Task.__post_init__``), so omitting
# "loops" makes the module-level ``@task(queue_name="loops")`` ``loop_timer`` fail the
# first time a shuffled collection order imports ``teatree.loops.timer_chains`` here.
DB_BACKEND = {"TASKS": tasks_setting()}


@pytest.fixture(autouse=True)
def _db_task_backend() -> object:
    with override_settings(**DB_BACKEND):
        yield


@pytest.fixture(autouse=True)
def _isolate_singleton_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the worker-singleton probe at an empty per-test dir.

    ``a_worker_is_running`` reads pid files under ``DATA_DIR``; the real machine dir may
    hold a live ``worker.pid`` (a running worker), which would non-deterministically stand the drain down. The
    probe itself is exercised against controlled pid files in ``TestWorkerSingletonProbe``.
    """
    from teatree.utils import singleton as singleton_mod

    monkeypatch.setattr(singleton_mod, "DATA_DIR", tmp_path / "singletons")
    (tmp_path / "singletons").mkdir()


def _backdate(hours: float) -> None:
    DBTaskResult.objects.update(enqueued_at=timezone.now() - dt.timedelta(hours=hours))


class TestExpireStaleReadyJobs:
    def test_expires_jobs_older_than_threshold_to_failed(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)

        retired = expire_stale_ready_jobs(threshold_hours=24)

        assert retired == {"refresh_followup_snapshot": 1}
        job = DBTaskResult.objects.get()
        assert job.status == TaskResultStatus.FAILED

    def test_records_a_reversible_reason_without_deleting(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)
        job_id = DBTaskResult.objects.get().id

        expire_stale_ready_jobs(threshold_hours=24)

        job = DBTaskResult.objects.get(id=job_id)
        assert job.status == TaskResultStatus.FAILED
        assert "stale threshold" in job.traceback
        assert job.args_kwargs is not None

    def test_leaves_fresh_jobs_untouched(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(1)

        retired = expire_stale_ready_jobs(threshold_hours=24)

        assert retired == {}
        assert DBTaskResult.objects.get().status == TaskResultStatus.READY

    def test_only_touches_ready_jobs(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)
        DBTaskResult.objects.update(status=TaskResultStatus.RUNNING)

        retired = expire_stale_ready_jobs(threshold_hours=24)

        assert retired == {}
        assert DBTaskResult.objects.get().status == TaskResultStatus.RUNNING

    def test_a_job_claimed_between_the_scan_and_the_write_is_not_clobbered(self) -> None:
        # ``set_failed`` is an unconditional save, so retiring the instance the SCAN read
        # rewrites a job an executor claimed in between — a RUNNING body reported FAILED
        # while it is still going. "Still READY" has to be re-proved at the write, which
        # is what retiring the first row while the second is claimed exercises.
        refresh_followup_snapshot.enqueue()
        refresh_followup_snapshot.enqueue()
        _backdate(50)
        first, second = sorted(DBTaskResult.objects.values_list("id", flat=True), key=str)
        real_set_failed = DBTaskResult.set_failed

        def _claim_the_other(job: DBTaskResult, exc: BaseException) -> None:
            other = second if job.id == first else first
            DBTaskResult.objects.filter(id=other).update(status=TaskResultStatus.RUNNING)
            real_set_failed(job, exc)

        with patch.object(DBTaskResult, "set_failed", _claim_the_other):
            retired = expire_stale_ready_jobs(threshold_hours=24)

        assert retired == {"refresh_followup_snapshot": 1}
        statuses = set(DBTaskResult.objects.values_list("status", flat=True))
        assert statuses == {TaskResultStatus.FAILED, TaskResultStatus.RUNNING}


class TestExpireStaleDefaultJobs:
    """``expire_stale_default_jobs`` scopes the sweep to the ``default`` queue only.

    The worker's startup + hourly expiry MUST leave the ``loops``-queue timer chains
    alone — the reconciler owns their staleness (stranded-RUNNING repair, surplus
    prune), and a shared cutoff sweep marking a stale timer FAILED would break the
    chain the reconciler just repaired.
    """

    def test_expires_a_stale_default_job(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)

        retired = expire_stale_default_jobs()

        assert retired == {"refresh_followup_snapshot": 1}
        assert DBTaskResult.objects.get().status == TaskResultStatus.FAILED

    def test_leaves_a_stale_loops_queue_timer_untouched(self) -> None:
        from teatree.loops.timer_chains import loop_timer

        refresh_followup_snapshot.enqueue()  # default queue — expirable
        loop_timer.enqueue("inbox")  # loops queue — the reconciler owns its staleness
        _backdate(50)  # both now well past the threshold

        retired = expire_stale_default_jobs()

        assert retired == {"refresh_followup_snapshot": 1}  # only the default-queue row
        assert DBTaskResult.objects.get(queue_name="loops").status == TaskResultStatus.READY
        assert DBTaskResult.objects.get(queue_name="default").status == TaskResultStatus.FAILED

    def test_worker_expiry_retires_every_headless_queue_but_not_control(self) -> None:
        from teatree.loops.timer_chains import loop_timer

        headless = ["default", "cheap", "coordinator", "periodic", "colleague_review", "teardown"]
        refresh_followup_snapshot.enqueue()
        for queue_name in headless[1:]:
            refresh_followup_snapshot.using(queue_name=queue_name).enqueue()
        loop_timer.enqueue("inbox")
        _backdate(50)

        assert ready_headless_depth() == len(headless)
        assert expire_stale_headless_jobs() == {"refresh_followup_snapshot": len(headless)}
        assert DBTaskResult.objects.filter(queue_name__in=headless, status=TaskResultStatus.FAILED).count() == len(
            headless
        )
        assert DBTaskResult.objects.get(queue_name="loops").status == TaskResultStatus.READY


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestDrainReadyBatch:
    def test_a_blocked_periodic_job_does_not_delay_a_ready_review(self) -> None:
        review_ran = threading.Event()
        refresh_followup_snapshot.using(queue_name=PERIODIC_TASK_QUEUE).enqueue()
        refresh_followup_snapshot.using(queue_name="colleague_review").enqueue()

        def observe(*, task_result: TaskResult, **_: object) -> None:
            if task_result.task.queue_name == PERIODIC_TASK_QUEUE:
                assert review_ran.wait(2)
            else:
                review_ran.set()

        signals.task_started.connect(observe)
        try:
            assert drain_ready_batch(max_jobs=2) == 2
        finally:
            signals.task_started.disconnect(observe)
        assert set(DBTaskResult.objects.values_list("status", flat=True)) == {TaskResultStatus.SUCCESSFUL}

    def test_cheap_review_lane_drains_before_coding_when_worker_is_absent(self) -> None:
        refresh_followup_snapshot.enqueue()
        refresh_followup_snapshot.using(queue_name="cheap").enqueue()

        assert drain_ready_batch(max_jobs=1) == 1
        assert DBTaskResult.objects.get(queue_name="cheap").status == TaskResultStatus.SUCCESSFUL
        assert DBTaskResult.objects.get(queue_name="default").status == TaskResultStatus.READY

    def test_a_colleagues_review_drains_before_the_shared_queues_when_worker_is_absent(self) -> None:
        refresh_followup_snapshot.enqueue()
        refresh_followup_snapshot.using(queue_name="cheap").enqueue()
        refresh_followup_snapshot.using(queue_name="colleague_review").enqueue()

        assert drain_ready_batch(max_jobs=1) == 1
        assert DBTaskResult.objects.get(queue_name="colleague_review").status == TaskResultStatus.SUCCESSFUL
        assert (
            DBTaskResult.objects.filter(queue_name__in=["default", "cheap"], status=TaskResultStatus.READY).count() == 2
        )

    def test_batch_gives_both_cheap_and_coding_a_turn(self) -> None:
        for _ in range(2):
            refresh_followup_snapshot.enqueue()
            refresh_followup_snapshot.using(queue_name="cheap").enqueue()

        assert drain_ready_batch(max_jobs=2) == 2
        assert DBTaskResult.objects.filter(queue_name="cheap", status=TaskResultStatus.SUCCESSFUL).count() == 1
        assert DBTaskResult.objects.filter(queue_name="default", status=TaskResultStatus.SUCCESSFUL).count() == 1

    def test_batch_gives_teardown_a_turn_beside_both_shared_queues(self) -> None:
        for queue_name in ("default", "cheap", "teardown"):
            for _ in range(2):
                refresh_followup_snapshot.using(queue_name=queue_name).enqueue()

        assert drain_ready_batch(max_jobs=3) == 3
        ran = DBTaskResult.objects.filter(status=TaskResultStatus.SUCCESSFUL).values_list("queue_name", flat=True)
        assert sorted(ran) == ["cheap", "default", "teardown"]

    def test_one_batch_runs_a_job_from_every_headless_queue(self) -> None:
        for queue_name in HEADLESS_TASK_QUEUES:
            refresh_followup_snapshot.using(queue_name=queue_name).enqueue()

        assert drain_ready_batch(max_jobs=len(HEADLESS_TASK_QUEUES)) == len(HEADLESS_TASK_QUEUES)
        assert ready_headless_depth() == 0

    def test_drains_and_runs_a_ready_job(self) -> None:
        refresh_followup_snapshot.enqueue()

        drained = drain_ready_batch(max_jobs=5)

        assert drained == 1
        assert DBTaskResult.objects.get().status == TaskResultStatus.SUCCESSFUL

    def test_empty_queue_idles_cleanly(self) -> None:
        assert drain_ready_batch(max_jobs=5) == 0

    def test_drain_is_bounded_by_max_jobs(self) -> None:
        for _ in range(4):
            refresh_followup_snapshot.enqueue()

        drained = drain_ready_batch(max_jobs=2)

        assert drained == 2
        assert DBTaskResult.objects.filter(status=TaskResultStatus.READY).count() == 2

    def test_stands_down_when_a_db_worker_holds_the_singleton(self) -> None:
        refresh_followup_snapshot.enqueue()

        with patch("teatree.loop.queue_drain.a_worker_is_running", return_value=True):
            drained = drain_ready_batch(max_jobs=5)

        assert drained == 0
        assert DBTaskResult.objects.get().status == TaskResultStatus.READY

    def test_a_failing_job_is_recorded_failed_without_crashing_the_drainer(self) -> None:
        execute_task.enqueue(999_999_999, "coding")

        drained = drain_ready_batch(max_jobs=5)

        assert drained == 1
        assert DBTaskResult.objects.get().status == TaskResultStatus.FAILED

    def test_no_running_worker_means_drain_proceeds(self) -> None:
        from teatree.loop.queue_drain import a_worker_is_running

        assert a_worker_is_running() is False

    def test_a_worker_is_running_reads_the_flock_not_the_recorded_pid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A live pid recorded in the file but NO flock held — the probe reads the kernel
        # lock (free), never the recyclable pid (which pid-file blindness read as "held").
        import os

        from teatree.loop.queue_drain import a_worker_is_running
        from teatree.utils import singleton as singleton_mod
        from teatree.utils.singleton import WORKER_SINGLETON

        monkeypatch.setattr(singleton_mod, "DATA_DIR", tmp_path)
        (tmp_path / f"{WORKER_SINGLETON}.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

        assert a_worker_is_running() is False


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestWorkerSingletonProbe:
    """The drain stands down for the REAL worker singleton, never a wrong-name ghost.

    The probe reads the SAME constant the worker acquires — the one ``WORKER_SINGLETON``
    (class:`LoopWorker`) — via the KERNEL flock, not the recorded pid. A live flock
    holder forces the tick drain to stand down; a stale pid alone (no live holder) does
    not.
    """

    @contextmanager
    def _hold_flock(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Generator[None]:
        from teatree.utils import singleton as singleton_mod

        monkeypatch.setattr(singleton_mod, "DATA_DIR", tmp_path)
        ready, release = threading.Event(), threading.Event()

        def _hold() -> None:
            with singleton_mod.singleton(name, pid_path=tmp_path / f"{name}.pid"):
                ready.set()
                release.wait(timeout=10)

        holder = threading.Thread(target=_hold)
        holder.start()
        try:
            assert ready.wait(timeout=5), "holder never acquired the flock"
            yield
        finally:
            release.set()
            holder.join(timeout=5)

    def test_drain_stands_down_for_live_worker_singleton(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.utils.singleton import WORKER_SINGLETON

        refresh_followup_snapshot.enqueue()
        with self._hold_flock(tmp_path, monkeypatch, WORKER_SINGLETON):
            assert drain_ready_batch(max_jobs=5) == 0
        assert DBTaskResult.objects.get().status == TaskResultStatus.READY

    def test_drain_stands_up_for_a_stale_pid_with_no_live_holder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A dead pid in the lock file but NO live flock holder: the drain must PROCEED,
        # never blocked by a ghost pid (the flock, not the pid, is the truth).
        from teatree.utils import singleton as singleton_mod
        from teatree.utils.singleton import WORKER_SINGLETON

        monkeypatch.setattr(singleton_mod, "DATA_DIR", tmp_path)
        (tmp_path / f"{WORKER_SINGLETON}.pid").write_text("999999999\n", encoding="utf-8")
        refresh_followup_snapshot.enqueue()

        assert drain_ready_batch(max_jobs=5) == 1

    def test_drain_proceeds_when_no_singleton_pid_is_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from teatree.utils import singleton as singleton_mod

        monkeypatch.setattr(singleton_mod, "DATA_DIR", tmp_path)  # empty dir — no pid file for any name
        refresh_followup_snapshot.enqueue()

        assert drain_ready_batch(max_jobs=5) == 1


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestDrainExcludesLoopsQueue:
    """loops-queue loop_timer rows run only on the worker's executors, never the tick drain."""

    def test_drain_never_runs_loops_queue_rows(self) -> None:
        from teatree.loops.timer_chains import loop_timer

        refresh_followup_snapshot.enqueue()  # default queue — drainable
        loop_timer.enqueue("inbox")  # loops queue — must be left for the worker
        drained = drain_ready_batch(max_jobs=5)

        assert drained == 1  # ONLY the default-queue job ran
        assert DBTaskResult.objects.get(queue_name="loops").status == TaskResultStatus.READY
        assert DBTaskResult.objects.get(queue_name="default").status == TaskResultStatus.SUCCESSFUL


def _admit_the_fleet() -> Loop:
    """One loop the layering admits, so the drain's fleet gate is open.

    The drain halts while the active preset admits ZERO loops, so a drain test on an
    empty ``Loop`` table would exercise the halt path and pass for the wrong reason.

    Cleared first for the same reason ``_stop_the_fleet`` clears: ``0001_postgres_start`` seeds
    ``dispatch`` among the default loops, so a bare create collides on ``name`` unless some
    earlier ``transaction=True`` test's flush happened to empty the table.
    """
    Loop.objects.all().delete()
    return Loop.objects.create(
        name="dispatch", script="src/teatree/loops/dispatch/loop.py", delay_seconds=60, enabled=True
    )


def _stop_the_fleet() -> None:
    """No Loop row for the layering to admit, so the drain's fleet gate is shut.

    Established here rather than inherited: ``0001_postgres_start`` seeds the default loops, and
    only some earlier ``transaction=True`` test's flush empties them — so a halt test that
    does not clear the table asserts a stop whichever test ran before it happened to leave.
    """
    Loop.objects.all().delete()


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestExpireThenDrain:
    @pytest.fixture(autouse=True)
    def _fleet(self) -> None:
        _admit_the_fleet()

    def test_stale_heavy_job_is_expired_before_it_can_run(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)

        result = expire_then_drain()

        assert result["retired"] == {"refresh_followup_snapshot": 1}
        assert result["drained"] == 0
        assert DBTaskResult.objects.get().status == TaskResultStatus.FAILED

    def test_stale_cheap_job_is_expired_before_it_can_run(self) -> None:
        refresh_followup_snapshot.using(queue_name="cheap").enqueue()
        _backdate(50)

        result = expire_then_drain()

        assert result["retired"] == {"refresh_followup_snapshot": 1}
        assert result["drained"] == 0
        assert DBTaskResult.objects.get().status == TaskResultStatus.FAILED

    def test_fresh_job_survives_expiry_and_drains(self) -> None:
        refresh_followup_snapshot.enqueue()

        result = expire_then_drain()

        assert result["retired"] == {}
        assert result["drained"] == 1
        assert DBTaskResult.objects.get().status == TaskResultStatus.SUCCESSFUL

    def test_leaves_a_stale_loops_queue_timer_untouched(self) -> None:
        # The expiry step is scoped to the `default` queue: a due `daily_at` successor
        # timer that just crossed the 24h threshold must NOT be retired to FAILED just
        # before it fires — the reconciler owns loops-queue staleness.
        from teatree.loops.timer_chains import loop_timer

        refresh_followup_snapshot.enqueue()  # default — expirable
        loop_timer.enqueue("inbox")  # loops — must survive
        _backdate(50)

        expire_then_drain()

        assert DBTaskResult.objects.get(queue_name="loops").status == TaskResultStatus.READY
        assert DBTaskResult.objects.get(queue_name="default").status == TaskResultStatus.FAILED


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestAJobAnotherSessionHolds:
    def test_a_ready_job_locked_by_another_session_is_left_for_it(self) -> None:
        refresh_followup_snapshot.enqueue()
        job = DBTaskResult.objects.get()

        with row_locked_by_another_session(DBTaskResult._meta.db_table, str(job.pk)):
            assert drain_ready_batch(max_jobs=1) == 0
            assert DBTaskResult.objects.get().status == TaskResultStatus.READY

        assert drain_ready_batch(max_jobs=1) == 1
        assert DBTaskResult.objects.get().status == TaskResultStatus.SUCCESSFUL


class TestThresholdConfig:
    def test_default_threshold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_QUEUE_STALE_HOURS", raising=False)
        assert stale_threshold_hours() == 24

    def test_override_via_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_QUEUE_STALE_HOURS", "48")
        assert stale_threshold_hours() == 48

    def test_blank_or_garbage_degrades_to_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_QUEUE_STALE_HOURS", "not-a-number")
        assert stale_threshold_hours() == 24

    def test_floor_prevents_instant_expiry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_QUEUE_STALE_HOURS", "0")
        assert stale_threshold_hours() == 1


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestDrainQueueCommand:
    """``manage.py loop_drain_queue`` — the dedicated reactive drain ``/loop`` (replaces the piggyback)."""

    @pytest.fixture(autouse=True)
    def _fleet(self) -> None:
        _admit_the_fleet()

    def test_command_runs_expire_then_drain_behind_the_lease(self) -> None:
        refresh_followup_snapshot.enqueue()

        call_command("loop_drain_queue")

        assert DBTaskResult.objects.get().status == TaskResultStatus.SUCCESSFUL

    def test_command_skips_when_lease_is_held(self) -> None:
        LoopLease.objects.acquire("loop-drain-queue", owner="other", lease_seconds=300)
        refresh_followup_snapshot.enqueue()

        call_command("loop_drain_queue")

        assert DBTaskResult.objects.get().status == TaskResultStatus.READY


class TestQueueCommand:
    def test_expire_stale_command_retires_old_jobs(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)

        call_command("queue", "expire-stale", "--hours", "24")

        assert DBTaskResult.objects.get().status == TaskResultStatus.FAILED

    def test_dry_run_does_not_mutate(self) -> None:
        refresh_followup_snapshot.enqueue()
        _backdate(50)

        call_command("queue", "expire-stale", "--hours", "24", "--dry-run")

        assert DBTaskResult.objects.get().status == TaskResultStatus.READY

    def test_expire_stale_command_leaves_the_loops_queue_alone(self) -> None:
        # The operator expiry is scoped to the `default` queue, matching the tick path —
        # a stale loops-queue timer is owned by the reconciler, never retired here.
        from teatree.loops.timer_chains import loop_timer

        refresh_followup_snapshot.enqueue()  # default
        loop_timer.enqueue("inbox")  # loops
        _backdate(50)

        call_command("queue", "expire-stale", "--hours", "24")

        assert DBTaskResult.objects.get(queue_name="loops").status == TaskResultStatus.READY
        assert DBTaskResult.objects.get(queue_name="default").status == TaskResultStatus.FAILED

    def test_status_command_is_read_only(self) -> None:
        refresh_followup_snapshot.enqueue()

        call_command("queue", "status")

        assert DBTaskResult.objects.get().status == TaskResultStatus.READY


class TestAdmissionScore:
    """Expedited tickets first, each group by stage: reviews, started pull requests, continuing work, auto-starts."""

    def _task(self, *, phase: str, parented: bool = False, expedited: bool = False) -> Task:
        url = f"https://x/{phase}/{Ticket.objects.count()}"
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR, issue_url=url, overlay="acme", extra=due_today(expedited=expedited)
        )
        session = Session.objects.create(ticket=ticket, agent_id=f"a-{ticket.pk}")
        parent = Task.objects.create(ticket=ticket, session=session, phase="planning") if parented else None
        return Task.objects.create(ticket=ticket, session=session, phase=phase, parent_task=parent)

    @staticmethod
    def _admission_order(tasks: list[Task]) -> list[int]:
        ranked = Task.objects.filter(pk__in=[task.pk for task in tasks]).annotate(**admission_priority_annotations())
        return list(ranked.order_by(*ADMISSION_ORDER).values_list("pk", flat=True))

    def _score(self, task: Task) -> int:
        row = Task.objects.annotate(**admission_priority_annotations()).get(pk=task.pk)
        return getattr(row, ADMISSION_SCORE_ALIAS)

    def test_the_five_classes_admit_in_order_whatever_their_age(self) -> None:
        new_ticket = self._task(phase="planning")
        continuing = self._task(phase="coding")
        expedited = self._task(phase="planning", expedited=True)
        review = self._task(phase="shipping")
        expedited_review = self._task(phase="critic_reviewing", expedited=True)

        assert self._admission_order([new_ticket, continuing, expedited, review, expedited_review]) == [
            expedited_review.pk,
            expedited.pk,
            review.pk,
            continuing.pk,
            new_ticket.pk,
        ]

    def test_a_nit_follow_up_ranks_after_real_work_even_during_review(self) -> None:
        nit_review = self._task(phase="reviewing")
        nit_review.ticket.extra = {"nit_follow_up": True}
        nit_review.ticket.save(update_fields=["extra"])
        real_new_ticket = self._task(phase="planning")

        assert self._admission_order([nit_review, real_new_ticket]) == [real_new_ticket.pk, nit_review.pk]

    def test_the_older_row_wins_a_tie(self) -> None:
        older, newer = self._task(phase="coding"), self._task(phase="coding")

        assert self._admission_order([newer, older]) == [older.pk, newer.pk]

    def test_started_pull_request_has_its_own_stage_score(self) -> None:
        started = self._task(phase="coding")
        PullRequest.objects.record_opened(
            ticket=started.ticket, url="https://github.com/example-org/example-repo/pull/804"
        )

        assert self._score(started) == 350

    def test_expedited_unstarted_work_beats_a_started_pull_request_after_park(self) -> None:
        started = self._task(phase="coding")
        PullRequest.objects.record_opened(
            ticket=started.ticket, url="https://github.com/example-org/example-repo/pull/805"
        )
        unstarted = self._task(phase="planning", expedited=True)
        Task.objects.filter(pk=started.pk).update(not_before=timezone.now() - dt.timedelta(seconds=1))

        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

        assert claimed is not None
        assert claimed.pk == unstarted.pk
        started.refresh_from_db()
        assert started.status == Task.Status.PENDING

    def test_started_review_beats_older_unstarted_review_in_its_lane(self) -> None:
        unstarted = self._task(phase="reviewing")
        started = self._task(phase="reviewing")
        PullRequest.objects.record_opened(
            ticket=started.ticket, url="https://github.com/example-org/example-repo/pull/806"
        )

        assert self._admission_order([unstarted, started]) == [started.pk, unstarted.pk]

    def test_planning_waiting_a_day_beats_lower_priority_continuing_work(self) -> None:
        planning = self._task(phase="planning")
        Task.objects.filter(pk=planning.pk).update(created_at=timezone.now() - dt.timedelta(hours=30))
        continuing = self._task(phase="coding")

        assert self._admission_order([planning, continuing]) == [planning.pk, continuing.pk]

    def test_the_loop_claim_takes_a_newer_review_before_an_older_coding_row(self) -> None:
        self._task(phase="coding")
        review = self._task(phase="reviewing")

        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

        assert claimed is not None
        assert claimed.pk == review.pk

    def test_loop_claim_serves_the_oldest_started_pull_request(self) -> None:
        newer = self._task(phase="coding")
        older = self._task(phase="coding")
        PullRequest.objects.record_opened(
            ticket=newer.ticket, url="https://github.com/example-org/example-repo/pull/801"
        )
        PullRequest.objects.record_opened(
            ticket=older.ticket, url="https://github.com/example-org/example-repo/pull/802"
        )
        first = Task.objects.create(
            ticket=older.ticket, session=older.session, phase="planning", status=Task.Status.COMPLETED
        )
        second = Task.objects.create(
            ticket=newer.ticket, session=newer.session, phase="planning", status=Task.Status.COMPLETED
        )
        Task.objects.filter(pk=first.pk).update(admitted_at=timezone.now() - dt.timedelta(days=3))
        Task.objects.filter(pk=second.pk).update(admitted_at=timezone.now() - dt.timedelta(days=1))

        claimed = Task.objects.claim_next_pending(claimed_by="test", ordering=admission_claim_order())

        assert claimed is not None
        assert claimed.pk == older.pk

    def test_review_lane_stays_above_started_coding(self) -> None:
        started = self._task(phase="coding")
        PullRequest.objects.record_opened(
            ticket=started.ticket, url="https://github.com/example-org/example-repo/pull/803"
        )
        review = self._task(phase="reviewing")

        assert self._admission_order([started, review]) == [review.pk, started.pk]

    def test_expedited_started_coding_ranks_before_a_plain_review(self) -> None:
        started = self._task(phase="coding", expedited=True)
        PullRequest.objects.record_opened(
            ticket=started.ticket, url="https://github.com/example-org/example-repo/pull/807"
        )
        review = self._task(phase="reviewing")

        assert self._admission_order([started, review]) == [started.pk, review.pk]

    def test_new_ticket_scoping_ranks_last(self) -> None:
        assert self._score(self._task(phase="scoping")) < self._score(self._task(phase="coding"))

    def test_short_verb_plan_ranks_last(self) -> None:
        # A short-verb ``plan`` row normalizes to the same auto-start band.
        assert self._score(self._task(phase="plan")) < self._score(self._task(phase="coding"))

    def test_parentless_replan_on_shipped_ticket_drains_with_continuing_work(self) -> None:
        replan = self._task(phase="planning")
        Ticket.objects.filter(pk=replan.ticket_id).update(state=Ticket.State.PR_OPENED)
        assert self._score(replan) == self._score(self._task(phase="coding"))

    def test_planning_on_a_work_started_ticket_ranks_last(self) -> None:
        planning = self._task(phase="planning")
        Ticket.objects.filter(pk=planning.ticket_id).update(state=Ticket.State.WORK_STARTED)
        assert self._score(planning) < self._score(self._task(phase="coding"))

    def test_planning_on_a_plan_recorded_ticket_drains_with_continuing_work(self) -> None:
        replan = self._task(phase="planning")
        Ticket.objects.filter(pk=replan.ticket_id).update(state=Ticket.State.PLAN_RECORDED)
        assert self._score(replan) == self._score(self._task(phase="coding"))

    def test_followup_planning_drains_with_continuing_work(self) -> None:
        # A planning task WITH a parent is continuing work, not a new-ticket start.
        assert self._score(self._task(phase="planning", parented=True)) == self._score(self._task(phase="coding"))


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db(transaction=True)
class TestDrainHaltsWhileTheFleetAdmitsNothing:
    """A posture that stops the fleet stops the reactive drain too, and says what it strands.

    The drain ran on regardless of any stop, which is what made the retired kill-switch read
    as a stop while work kept being claimed and run behind it. The halt is only honest if it
    is loud, so the depth it strands is measured and reported rather than implied.
    """

    @pytest.fixture(autouse=True)
    def _fleet(self) -> None:
        _stop_the_fleet()

    def test_it_halts_and_reports_the_queue_it_strands(self) -> None:
        refresh_followup_snapshot.enqueue()
        refresh_followup_snapshot.using(queue_name="cheap").enqueue()

        result = expire_then_drain()

        assert result == {"retired": {}, "drained": 0, "halted": True, "stranded": 2}
        assert DBTaskResult.objects.filter(status=TaskResultStatus.READY).count() == 2

    def test_an_admitting_fleet_drains_the_same_job(self) -> None:
        # Anti-vacuity twin: the halt is the FLEET's doing, not an unrelated refusal.
        _admit_the_fleet()
        refresh_followup_snapshot.enqueue()

        result = expire_then_drain()

        assert result["halted"] is False
        assert result["drained"] == 1

    def test_the_command_names_the_halt_rather_than_reporting_a_clean_cycle(self) -> None:
        refresh_followup_snapshot.enqueue()
        err = io.StringIO()

        call_command("loop_drain_queue", stderr=err)

        assert "admits ZERO loops" in err.getvalue()
