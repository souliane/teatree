"""Tick-driven draining and stale-job expiry for the django-tasks DB queue.

The DB-backed django-tasks queue (``DBTaskResult``, backend
``django_tasks_db.DatabaseBackend``) only advances when *something* drains
it. ``t3 <overlay> worker`` spawns ``manage.py db_worker`` subprocesses, but
that is a manual machine-wide singleton nobody keeps alive — so enqueued
``execute_task`` / ``execute_provision`` / ``execute_ship`` jobs sit
in ``READY`` forever (the loop is tick-driven and session-bound; it
assumes no always-on OS daemon).

This module closes that gap inside the existing tick, with no new daemon:

:func:`drain_ready_batch` runs a *bounded* batch of READY jobs in-process,
mirroring ``db_worker``'s claim/run/finish semantics (lock the row, claim it so
a concurrent drainer can't double-run it, execute, mark successful/failed). It
idles cleanly — an empty queue returns immediately.

:func:`expire_stale_ready_jobs` retires READY jobs older than a threshold by
marking them ``FAILED`` (the queue's only terminal non-run state) with a
descriptive traceback, so a freshly-supervised drainer never blind-fires heavy
provision/ship/teardown jobs that have been queued for days. FAILED is
reversible — the row, its args, and the reason are all preserved; nothing is
hard-deleted.

Both are driven by the dedicated reactive drain-queue ``/loop``
(the worker's drain-queue loop → the ``loop_drain_queue`` management command →
:func:`expire_then_drain`, behind the ``loop-drain-queue`` ``LoopLease``). The drain
refuses to run while a live worker holds the ``worker`` singleton flock
(:data:`~teatree.utils.singleton.WORKER_SINGLETON` — probed via the same constant
the workers acquire) AND while the active preset admits zero loops, so a posture that
stops the fleet stops this path too rather than going on running work behind it. It
drains the ``default`` and ``cheap`` headless queues; the ``loops``-queue ``loop_timer``
rows advance ONLY on the worker's pinned executors.
"""

import datetime as dt
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import TypedDict

from django.core.exceptions import SuspiciousOperation
from django.db import models, transaction
from django.db.utils import OperationalError
from django.utils import timezone

from teatree.core.modelkit.db_retry import is_transient_lock_error
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_KINDS
from teatree.loops.enable_verdict import fleet_admits_work
from teatree.task_queues import (
    COORDINATOR_TASK_QUEUE,
    DEFAULT_TASK_QUEUE,
    HEADLESS_TASK_QUEUES,
    LOOP_LANE_TASK_QUEUE,
    PERIODIC_TASK_QUEUE,
)
from teatree.utils.thread_db import close_thread_db_connections

logger = logging.getLogger(__name__)

_STALE_THRESHOLD_DEFAULT_HOURS = 24
_DRAIN_BATCH_DEFAULT = 5


class StaleQueueJobError(RuntimeError):
    """Recorded as the failure reason on a READY job retired for being stale.

    Carries a terminal, non-run outcome onto the ``DBTaskResult`` row via
    ``set_failed`` — the row, its args, and this reason survive, so the
    expiry is auditable and reversible (re-enqueue is possible) rather than a
    hard delete.
    """


def stale_threshold_hours() -> int:
    """Stale-READY age threshold in hours (``T3_QUEUE_STALE_HOURS``, default 24, floor 1).

    A blank or non-integer override degrades to the default rather than
    crashing the tick; the 1h floor keeps a fat-fingered ``0`` from retiring
    jobs the instant they are enqueued.
    """
    raw = os.environ.get("T3_QUEUE_STALE_HOURS", str(_STALE_THRESHOLD_DEFAULT_HOURS)).strip()
    if not raw:
        return _STALE_THRESHOLD_DEFAULT_HOURS
    try:
        return max(1, int(raw))
    except ValueError:
        return _STALE_THRESHOLD_DEFAULT_HOURS


def drain_batch_size() -> int:
    """Per-tick in-process work drain size (``T3_QUEUE_DRAIN_BATCH``, default 5, floor 1).

    The loop and coordinator executors have their own bounds.
    """
    raw = os.environ.get("T3_QUEUE_DRAIN_BATCH", str(_DRAIN_BATCH_DEFAULT)).strip()
    if not raw:
        return _DRAIN_BATCH_DEFAULT
    try:
        return max(1, int(raw))
    except ValueError:
        return _DRAIN_BATCH_DEFAULT


def a_worker_is_running() -> bool:
    """True iff a live worker holds the worker-singleton flock.

    The ``LoopWorker`` (``t3 worker``) acquires the
    ONE :data:`~teatree.utils.singleton.WORKER_SINGLETON` (``"worker"``) flock. The
    probe imports the SAME constant the workers acquire — so the name can never drift
    — and stands the in-process tick drain down while it is alive, so the two never
    claim the same rows. It reads the KERNEL flock, not the recorded pid: a stale/dead
    pid in the lock file can never blind the stand-down while a worker is live, and a
    recycled pid can never fake a holder. The non-blocking probe acquires and
    releases when free, so it never disturbs a running worker.
    """
    from teatree.utils.singleton import WORKER_SINGLETON, flock_is_held

    return flock_is_held(WORKER_SINGLETON)


def _fail_if_still_ready(job_pk: uuid.UUID, reason: StaleQueueJobError, *, name: str) -> bool:
    """Mark one job FAILED only while it is STILL ``READY``. Returns True iff it retired it.

    ``set_failed`` is an unconditional ``save``, so retiring the instance the SCAN read
    clobbers a job an executor claimed in between — a RUNNING job rewritten to FAILED
    while its body is mid-flight. Re-reading the row inside the write transaction turns
    that read-then-write into a compare-and-swap: the re-read locks the row for the whole block.
    """
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    try:
        with transaction.atomic():
            still_ready = (
                DBTaskResult.objects.select_for_update().filter(pk=job_pk, status=TaskResultStatus.READY).first()
            )
            if still_ready is None:
                return False
            still_ready.set_failed(reason)
    except OperationalError as exc:
        logger.warning("Could not expire stale job %s (%s): %s", job_pk, name, exc)
        return False
    return True


def expire_stale_ready_jobs(*, threshold_hours: int | None = None, queue_name: str | None = None) -> dict[str, int]:
    """Retire READY jobs older than the threshold, returning a count by task name.

    Conservative by design: only ``READY`` jobs whose ``enqueued_at`` predates
    ``now - threshold`` are touched; RUNNING/finished jobs and fresh READY jobs
    are left alone — and "still READY" is re-proved under a row lock at the write
    (:func:`_fail_if_still_ready`), not merely at the scan. Each retired job is marked
    ``FAILED`` via ``set_failed`` — the queue's terminal non-run state — carrying a
    :class:`StaleQueueJobError` so the reason is recorded and the row stays
    inspectable/re-enqueueable. No hard delete.

    ``queue_name`` scopes the sweep to one queue when given. The worker's
    startup + hourly expiry pass both headless queues (via
    :func:`expire_stale_headless_jobs`) so it never touches the ``loops``-queue
    timer chains — those are owned by the reconciler's own staleness repair
    (stranded-RUNNING / surplus prune), and a shared cutoff sweep would fight it.
    """
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    hours = threshold_hours if threshold_hours is not None else stale_threshold_hours()
    cutoff = timezone.now() - dt.timedelta(hours=hours)
    stale = DBTaskResult.objects.filter(status=TaskResultStatus.READY, enqueued_at__lt=cutoff)
    if queue_name is not None:
        stale = stale.filter(queue_name=queue_name)

    retired: dict[str, int] = {}
    for job in stale.iterator():
        name = job.task_name
        reason = StaleQueueJobError(
            f"Expired READY job {job.id} ({name}): enqueued {job.enqueued_at.isoformat()}, "
            f"older than the {hours}h stale threshold; retired without running."
        )
        if not _fail_if_still_ready(job.pk, reason, name=name):
            continue
        retired[name] = retired.get(name, 0) + 1
    if retired:
        logger.info("Expired %d stale READY job(s) older than %dh: %s", sum(retired.values()), hours, retired)
    return retired


def expire_stale_default_jobs(*, threshold_hours: int | None = None) -> dict[str, int]:
    """Retire stale READY jobs on the ``default`` queue only — the heavy FSM/headless backlog.

    Called by :func:`expire_stale_headless_jobs` before worker startup and during
    hourly maintenance. It leaves ``loops`` timers to the reconciler; a shared cutoff
    could retire a live ``daily_at`` successor just before it fires.
    """
    return expire_stale_ready_jobs(threshold_hours=threshold_hours, queue_name=DEFAULT_TASK_QUEUE)


def expire_stale_headless_jobs(*, threshold_hours: int | None = None) -> dict[str, int]:
    """Retire stale coding, cheap and reserved-queue jobs before any worker executor starts."""
    retired = expire_stale_default_jobs(threshold_hours=threshold_hours)
    for queue_name in (queue for queue in HEADLESS_TASK_QUEUES if queue != DEFAULT_TASK_QUEUE):
        for name, count in expire_stale_ready_jobs(threshold_hours=threshold_hours, queue_name=queue_name).items():
            retired[name] = retired.get(name, 0) + count
    return retired


def _run_one_ready_job(queue_name: str) -> bool:
    """Claim and run a single READY job, mirroring ``db_worker.run_task``.

    Returns ``True`` if a job was claimed and executed (success OR failure —
    both are terminal outcomes that drain the queue), ``False`` when no READY
    job was available. The row is locked + claimed inside an exclusive
    transaction so a concurrent drainer cannot pick the same job.

    The caller selects one headless queue; the self-rescheduling ``loop_timer``
    chains ride ``loops`` and run ONLY on the worker's pinned executors.
    """
    from django.db import close_old_connections
    from django.tasks import DEFAULT_TASK_BACKEND_ALIAS, signals
    from django.utils.crypto import get_random_string
    from django_tasks_db.models import DBTaskResult
    from django_tasks_db.utils import exclusive_transaction

    worker_id = f"tickdrain-{os.getpid()}-{get_random_string(32)}"
    ready = DBTaskResult.objects.ready().filter(backend_name=DEFAULT_TASK_BACKEND_ALIAS).filter(queue_name=queue_name)

    with exclusive_transaction(ready.db):
        try:
            job = ready.get_locked()
        except OperationalError as exc:
            if is_transient_lock_error(exc):
                return False
            raise
        if job is None:
            return False
        job.claim(worker_id)

    try:
        task = job.task
        task_result = job.task_result
        backend_type = task.get_backend()
        signals.task_started.send(sender=backend_type, task_result=task_result)
        if task.takes_context:
            from django.tasks import TaskContext

            return_value = task.call(TaskContext(task_result=task_result), *task_result.args, **task_result.kwargs)
        else:
            return_value = task.call(*task_result.args, **task_result.kwargs)
        job.set_successful(return_value)
        signals.task_finished.send(sender=backend_type, task_result=job.task_result)
    except BaseException as exc:  # noqa: BLE001 — match db_worker: any task error becomes a FAILED row, never crashes the drainer
        job.set_failed(exc)
        try:
            sender = type(job.task.get_backend())
            signals.task_finished.send(sender=sender, task_result=job.task_result)
        except (ImportError, SuspiciousOperation):
            logger.exception("Drained task id=%s failed unexpectedly", job.id)
    finally:
        close_old_connections()
    return True


class _DrainBatch:
    shared = tuple(
        queue
        for queue in HEADLESS_TASK_QUEUES
        if queue not in {COORDINATOR_TASK_QUEUE, PERIODIC_TASK_QUEUE, LOOP_LANE_TASK_QUEUE}
    )
    work = (LOOP_LANE_TASK_QUEUE, *shared)

    @staticmethod
    def reserved() -> dict[str, int]:
        from teatree.core import managers_admission

        return {
            COORDINATOR_TASK_QUEUE: managers_admission.ADMIN_COORDINATING_SEATS,
            PERIODIC_TASK_QUEUE: len(LOOP_RUN_KINDS),
        }

    @classmethod
    def run(cls, max_jobs: int | None) -> int:
        from django_tasks_db.models import DBTaskResult

        reserved = cls.reserved()
        if max_jobs is not None and max_jobs <= 1:
            return int(max_jobs == 1 and any(_run_one_ready_job(queue) for queue in (*reserved, *cls.work)))
        pending = DBTaskResult.objects.ready().filter(queue_name__in=reserved)
        counts = dict(pending.values("queue_name").annotate(jobs=models.Count("pk")).values_list("queue_name", "jobs"))
        queues = [queue for queue, width in reserved.items() for _ in range(min(counts.get(queue, 0), width))]
        if max_jobs is not None:
            queues = queues[: max_jobs - 1]
        if not queues:
            return cls._work(max_jobs if max_jobs is not None else drain_batch_size())
        with ThreadPoolExecutor(max_workers=len(queues), thread_name_prefix="reserved-drain") as executor:
            reserved = [executor.submit(cls._reserved_job, queue) for queue in queues]
            remaining = max_jobs - len(reserved) if max_jobs is not None else drain_batch_size()
            return cls._work(remaining) + sum(result.result() for result in reserved)

    @staticmethod
    def _reserved_job(queue: str) -> bool:
        try:
            return _run_one_ready_job(queue)
        finally:
            close_thread_db_connections()

    @classmethod
    def _work(cls, limit: int) -> int:
        for index in range(limit):
            turn = index % len(cls.shared)
            queues = (LOOP_LANE_TASK_QUEUE, *cls.shared[turn:], *cls.shared[:turn])
            if not any(_run_one_ready_job(queue) for queue in queues):
                return index
        return limit


def drain_ready_batch(*, max_jobs: int | None = None) -> int:
    if a_worker_is_running():
        logger.debug("Skipping in-process queue drain: a live worker holds a worker singleton.")
        return 0
    drained = _DrainBatch.run(max_jobs)
    if drained:
        logger.info("Tick drained %d queued job(s) in-process.", drained)
    return drained


class DrainCycle(TypedDict):
    """One reactive drain cycle's outcome — what it retired, what it ran, what it stranded."""

    retired: dict[str, int]
    drained: int
    halted: bool
    stranded: int


def expire_then_drain() -> DrainCycle:
    """Expire stale READY jobs, then drain a bounded batch of the fresh remainder.

    The expiry runs *first* so a stale heavy job (a 12-day-old provision/ship/
    teardown) is retired to ``FAILED`` before the drain can ever claim and run
    it. Only jobs newer than the stale threshold survive to be drained.

    Scoped to the two headless queues: the reactive ``loops``-queue ``loop_timer``
    chains are owned by the reconciler's own staleness repair, so a shared cutoff
    sweep here would mark a due ``daily_at`` successor timer FAILED the instant it
    crosses the 24 h threshold and retire the live chain just before it fires.

    A posture admitting zero loops halts the whole cycle, and says how deep the queue it
    is stranding is: a stop nobody can measure is how the retired kill-switch came to read
    as a stop while this path went on running work.
    """
    if not fleet_admits_work():
        stranded = ready_headless_depth()
        logger.warning(
            "the active preset admits ZERO loops — the reactive drain is HALTED with %d READY headless job(s) "
            "stranded. They keep until a posture admits work again; `t3 loop preset show` names the posture.",
            stranded,
        )
        return {"retired": {}, "drained": 0, "halted": True, "stranded": stranded}
    retired = expire_stale_headless_jobs()
    drained = drain_ready_batch()
    return {"retired": retired, "drained": drained, "halted": False, "stranded": 0}


def ready_headless_depth() -> int:
    """How many READY headless jobs are waiting — the strand report's number."""
    from django.tasks import TaskResultStatus
    from django_tasks_db.models import DBTaskResult

    return DBTaskResult.objects.filter(status=TaskResultStatus.READY, queue_name__in=HEADLESS_TASK_QUEUES).count()
