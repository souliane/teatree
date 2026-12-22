"""Lock-tolerant executor threads for the worker's queue slots, and the deadline a job may keep its seat for."""

import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast, override

from django.conf import settings
from django.db import OperationalError
from django.tasks import DEFAULT_TASK_BACKEND_ALIAS, Task
from django_tasks_db.management.commands.db_worker import Worker
from django_tasks_db.models import DBTaskResult

from teatree.core.modelkit.db_retry import is_connection_failure, is_transient_lock_error
from teatree.utils.thread_db import close_thread_db_connections

logger = logging.getLogger(__name__)

EXECUTOR_INTERVAL_SECONDS = 1.0
LOCK_BACKOFF_FIRST_SECONDS = 0.5
LOCK_BACKOFF_CAP_SECONDS = 8.0
LOCK_QUIET_SECONDS = 60.0
LOCK_ALERT_SECONDS = 600.0
EXECUTOR_HEALTH_WINDOW_SECONDS = 600.0
SEAT_DEADLINES_SETTING = "FACTORY_JOB_DEADLINES"
SEAT_BODY_THREAD_PREFIX = "seat-body"


class Executor(Protocol):
    running: bool

    def run(self) -> None: ...


class Handle(Protocol):
    @property
    def degraded(self) -> bool: ...

    def is_alive(self) -> bool: ...

    def join(self, timeout: float | None = None) -> None: ...


class CheckpointSlot(Protocol):
    executor: Executor
    handle: Handle


class CheckpointClock(Protocol):
    @property
    def begin_exit(self) -> Callable[[str], None]: ...

    @property
    def monotonic(self) -> Callable[[], float]: ...

    @property
    def sleep(self) -> Callable[[float], None]: ...


@dataclass(frozen=True)
class CheckpointControl:
    stop_requested: Callable[[], bool]
    refresh_master: Callable[[], None]
    master_refresh_seconds: float


def checkpoint_executor_threads(
    slots: Sequence[CheckpointSlot],
    reason: str,
    grace_seconds: float,
    clock: CheckpointClock,
    control: CheckpointControl,
) -> None:
    clock.begin_exit(reason)
    for slot in slots:
        slot.executor.running = False
    deadline = clock.monotonic() + grace_seconds
    control.refresh_master()
    refresh_interval = max(control.master_refresh_seconds, EXECUTOR_INTERVAL_SECONDS)
    next_refresh = clock.monotonic() + refresh_interval
    while not control.stop_requested() and any(slot.handle.is_alive() for slot in slots):
        now = clock.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            logger.error("Executor pool still active after checkpoint grace: %s", reason)
            break
        if now >= next_refresh:
            control.refresh_master()
            next_refresh = now + refresh_interval
        clock.sleep(min(remaining, EXECUTOR_INTERVAL_SECONDS, next_refresh - now))


class SeatDeadlineExceededError(RuntimeError):
    """A job outlived the deadline of the executor seat it ran on, and the seat went back to the pool."""


def seat_deadline_seconds(task_path: str) -> float | None:
    """How long a job of *task_path* may keep a seat, from ``FACTORY_JOB_DEADLINES``; ``None`` for no deadline."""
    seconds = (getattr(settings, SEAT_DEADLINES_SETTING, None) or {}).get(task_path)
    return float(seconds) if seconds else None


class _Body:
    """One job body on a thread of its own, so the seat that waits for it can leave."""

    def __init__(self, call: Callable[..., object], job: str) -> None:
        self.call = call
        self.job = job
        self.value: object = None
        self.error: BaseException | None = None
        self.finished = threading.Event()
        self.abandoned = False
        self._lock = threading.Lock()

    def run(self, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        try:
            self.value = self.call(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 — the seat thread records it
            self.error = exc
        finally:
            close_thread_db_connections()
            with self._lock:
                self.finished.set()
                late = self.abandoned
            if late:
                logger.warning("job %s ended after its seat was released; its result was dropped", self.job)

    def abandon(self) -> bool:
        """Give the body up unless it ended in the meantime; say whether it was given up."""
        with self._lock:
            if not self.finished.is_set():
                self.abandoned = True
            return self.abandoned


class _DeadlinedTask:
    """The job's task, whose body runs on its own thread while the seat waits for it no longer than the deadline."""

    def __init__(self, task: Task[..., object], row: DBTaskResult, seat: str, seconds: float) -> None:
        self._task = task
        self._row = row
        self._seat = seat
        self._seconds = seconds

    def __getattr__(self, name: str) -> object:
        return getattr(self._task, name)

    def call(self, *args: object, **kwargs: object) -> object:
        body = _Body(self._task.call, str(self._row.id))
        thread = threading.Thread(
            target=body.run, args=(args, kwargs), name=f"{SEAT_BODY_THREAD_PREFIX}-{self._row.id}", daemon=True
        )
        thread.start()
        if body.finished.wait(self._seconds) or not body.abandon():
            if body.error is not None:
                raise body.error
            return body.value
        message = (
            f"{self._row.task_path} (job {self._row.id}) was still running {self._seconds:g}s after it took "
            f"executor seat {self._seat}; the seat went back to the pool and the job was left to end on its own, "
            "its result dropped"
        )
        logger.error(message)
        raise SeatDeadlineExceededError(message)


class _DeadlinedRow:
    """The job's queue row, which hands out the deadlined task and is otherwise the row itself."""

    def __init__(self, row: DBTaskResult, seat: str, seconds: float) -> None:
        self._row = row
        self._seat = seat
        self._seconds = seconds

    def __getattr__(self, name: str) -> object:
        return getattr(self._row, name)

    @property
    def task(self) -> _DeadlinedTask:
        return _DeadlinedTask(self._row.task, self._row, self._seat, self._seconds)


class DeadlinedWorker(Worker):
    """A worker whose seat comes back when a job named in ``FACTORY_JOB_DEADLINES`` outlives its deadline.

    A thread cannot be stopped from outside, so the body of such a job runs on a daemon thread and the
    seat waits for it at most the deadline. Past it the job is recorded FAILED with the reason, and the
    seat claims the next job. The body is left to end on its own and never writes the row afterwards.
    """

    @override
    def run_task(self, db_task_result: DBTaskResult) -> None:
        seconds = seat_deadline_seconds(db_task_result.task_path)
        if seconds is None:
            super().run_task(db_task_result)
            return
        super().run_task(cast("DBTaskResult", _DeadlinedRow(db_task_result, self.worker_id, seconds)))


def build_executor(queue_name: str, worker_id: str) -> Worker:
    return DeadlinedWorker(
        queue_names=queue_name.split(","),
        interval=EXECUTOR_INTERVAL_SECONDS,
        batch=False,
        backend_name=DEFAULT_TASK_BACKEND_ALIAS,
        startup_delay=False,
        max_tasks=None,
        worker_id=worker_id,
        excluded_queue_names=[],
    )


@dataclass
class LockTolerantRun:
    executor: Executor
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    _degraded: bool = field(default=False, init=False)
    _last_lock_at: float | None = field(default=None, init=False)

    @property
    def degraded(self) -> bool:
        return (
            self._degraded
            and self._last_lock_at is not None
            and self.monotonic() - self._last_lock_at < LOCK_QUIET_SECONDS
        )

    def run(self) -> None:
        delay = LOCK_BACKOFF_FIRST_SECONDS
        streak_started: float | None = None
        next_alert = 0.0
        attempts = 0
        try:
            while self.executor.running:
                started = self.monotonic()
                alert_due = False
                try:
                    self.executor.run()
                except OperationalError as exc:
                    if not (is_transient_lock_error(exc) or is_connection_failure(exc)):
                        raise
                    now = self.monotonic()
                    if streak_started is None or now - started >= LOCK_QUIET_SECONDS:
                        streak_started = now
                        delay = LOCK_BACKOFF_FIRST_SECONDS
                        attempts = 0
                        next_alert = now + LOCK_ALERT_SECONDS
                        self._degraded = False
                    attempts += 1
                    self._last_lock_at = now
                    age = now - streak_started
                    logger.warning(
                        "Executor database lock attempt %d (%.0fs streak); retrying in %.1fs", attempts, age, delay
                    )
                    if now >= next_alert:
                        self._degraded = True
                        next_alert = now + LOCK_ALERT_SECONDS
                        alert_due = True
                else:
                    return
                finally:
                    close_thread_db_connections()
                if alert_due:
                    logger.error("Executor database lock has persisted for %.0fs; still retrying", age)
                self._wait(delay)
                delay = min(delay * 2, LOCK_BACKOFF_CAP_SECONDS)
        finally:
            self._degraded = False

    def _wait(self, seconds: float) -> None:
        remaining = seconds
        while remaining > 0 and self.executor.running:
            duration = min(remaining, EXECUTOR_INTERVAL_SECONDS)
            self.sleep(duration)
            remaining -= duration


class LockTolerantThread(threading.Thread):
    def __init__(self, runner: LockTolerantRun) -> None:
        super().__init__(target=runner.run, daemon=True)
        self._runner = runner

    @property
    def degraded(self) -> bool:
        return self._runner.degraded


def spawn_executor_thread(
    executor: Executor,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Handle:
    thread = LockTolerantThread(LockTolerantRun(executor, sleep=sleep, monotonic=monotonic))
    thread.start()
    return thread
