"""A job that keeps its executor seat past its deadline is failed with the reason, and the seat claims the next job."""

import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from django.tasks import Task, TaskResultStatus, task
from django.test import override_settings
from django_tasks_db.models import DBTaskResult

import teatree
from teatree.core.models import LoopLease, Ticket
from teatree.core.tasks import execute_teardown
from teatree.loops.executor_thread import (
    SEAT_BODY_THREAD_PREFIX,
    SeatDeadlineExceededError,
    build_executor,
    seat_deadline_seconds,
)
from teatree.seam_default.overlay_settings import SEAT_DEADLINES
from teatree.started_tickets import push_job
from teatree.utils import db

SEAT = "worker-7-3-default,cheap"
DEADLINE = 0.3
STUCK = "stuck"
REQUESTS = (
    push_job.Request(path="/nowhere", branch=STUCK, sha="a" * 40),
    push_job.Request(path="/nowhere", branch="fine", sha="b" * 40),
)
EXECUTOR_LOGGER = "teatree.loops.executor_thread"
RELEASED = threading.Event()


@task()
def holds_its_seat() -> str:
    RELEASED.wait(30)
    return "ended late"


@task()
def answers(value: int) -> int:
    return value * 2


@task()
def explodes() -> None:
    msg = "boom"
    raise ValueError(msg)


@task()
def names_its_thread() -> str:
    return threading.current_thread().name


def _path(job: Task) -> str:
    return job.module_path


def _bodies() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith(SEAT_BODY_THREAD_PREFIX)]


@pytest.fixture(autouse=True)
def _no_body_outlives_its_test() -> Iterator[None]:
    RELEASED.clear()
    yield
    RELEASED.set()
    for thread in _bodies():
        thread.join(10)
    assert not _bodies()


@pytest.fixture
def deadline() -> Iterator[None]:
    shipped = {
        _path(holds_its_seat): DEADLINE,
        _path(answers): DEADLINE,
        _path(explodes): DEADLINE,
        _path(names_its_thread): DEADLINE,
        push_job.push_stranded_branches.module_path: DEADLINE,
    }
    with override_settings(FACTORY_JOB_DEADLINES=shipped):
        yield


def _row(job_id: str) -> DBTaskResult:
    return DBTaskResult.objects.get(id=job_id)


def _run_on_the_seat(job_id: str) -> DBTaskResult:
    _row(job_id).claim(SEAT)
    build_executor("default,cheap", SEAT).run_task(_row(job_id))
    return _row(job_id)


def _run_the_seat_until_the_queue_is_empty() -> None:
    executor = build_executor("default,cheap", SEAT)
    executor.batch = True
    executor.interval = 0
    executor.run()


def _hung_unless_stuck_free(request: push_job.Request, **_given: object) -> push_job.Push:
    if request["branch"] == STUCK:
        RELEASED.wait(30)
    return push_job.Push(**request, landed=True, pushed_sha=request["sha"], detail="", notes="")


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("deadline")
class TestAJobThatHangsReleasesItsSeat:
    def test_the_seat_is_back_within_the_deadline_and_the_job_is_failed_with_the_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        job_id = str(holds_its_seat.enqueue().id)
        started = time.monotonic()

        with caplog.at_level(logging.ERROR):
            row = _run_on_the_seat(job_id)

        assert time.monotonic() - started < 5
        assert row.status == TaskResultStatus.FAILED
        assert row.exception_class_path.endswith(SeatDeadlineExceededError.__name__)
        reason = row.traceback.strip().splitlines()[-1]
        assert job_id in reason
        assert SEAT in reason
        assert f"{DEADLINE:g}s" in reason
        assert _path(holds_its_seat) in reason
        [named] = [record for record in caplog.records if record.name == EXECUTOR_LOGGER]
        assert named.levelno == logging.ERROR
        assert named.getMessage() == reason.split(": ", 1)[1]

    def test_the_same_seat_then_claims_the_next_job_and_runs_it(self) -> None:
        stuck = str(holds_its_seat.enqueue().id)
        next_in_line = str(answers.enqueue(21).id)

        _run_the_seat_until_the_queue_is_empty()

        assert _row(stuck).status == TaskResultStatus.FAILED
        assert _row(next_in_line).status == TaskResultStatus.SUCCESSFUL
        assert _row(next_in_line).return_value == 42
        assert _row(stuck).started_at < _row(next_in_line).started_at

    def test_a_stuck_push_does_not_keep_the_seat_from_the_next_ticket_and_keeps_its_own_reservation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tickets = [Ticket.objects.create(state=Ticket.State.REVIEW_REQUESTED).pk for _ in REQUESTS]
        stuck, fine = (push_job.queue(ticket, [request]) for ticket, request in zip(tickets, REQUESTS, strict=True))
        monkeypatch.setattr(push_job, "_push", _hung_unless_stuck_free)

        _run_the_seat_until_the_queue_is_empty()

        first, second = (push_job.PushJob.latest(ticket) for ticket in tickets)
        assert first is not None
        assert second is not None
        assert _row(stuck).status == TaskResultStatus.FAILED
        assert "seat" in first.crash
        assert not first.landed
        assert second.landed
        assert _row(fine).status == TaskResultStatus.SUCCESSFUL
        assert LoopLease.objects.get(name=push_job.reservation_name(tickets[0])).owner != ""
        RELEASED.set()
        for thread in _bodies():
            thread.join(10)
        assert LoopLease.objects.get(name=push_job.reservation_name(tickets[0])).owner == ""

    def test_a_body_that_ends_after_its_seat_left_never_writes_the_row_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        job_id = str(holds_its_seat.enqueue().id)
        row = _run_on_the_seat(job_id)
        failed_at = row.finished_at

        with caplog.at_level(logging.WARNING):
            RELEASED.set()
            for thread in _bodies():
                thread.join(10)

        after = _row(job_id)
        assert (after.status, after.finished_at, after.return_value) == (TaskResultStatus.FAILED, failed_at, None)
        dropped = [record.getMessage() for record in caplog.records if "result was dropped" in record.getMessage()]
        assert [message for message in dropped if job_id in message] == dropped != []


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("deadline")
class TestAJobThatEndsWithinItsDeadlineIsRecordedAsEver:
    def test_its_return_value_is_recorded_by_the_seat(self) -> None:
        row = _run_on_the_seat(str(answers.enqueue(4).id))

        assert (row.status, row.return_value) == (TaskResultStatus.SUCCESSFUL, 8)

    def test_its_body_ran_on_a_thread_of_its_own(self) -> None:
        row = _run_on_the_seat(str(names_its_thread.enqueue().id))

        assert row.return_value.startswith(SEAT_BODY_THREAD_PREFIX)

    def test_its_own_error_is_recorded_with_its_traceback(self) -> None:
        row = _run_on_the_seat(str(explodes.enqueue().id))

        assert row.status == TaskResultStatus.FAILED
        assert row.exception_class_path == "builtins.ValueError"
        assert row.traceback.strip().splitlines()[-1] == "ValueError: boom"
        assert "in explodes" in row.traceback


@pytest.mark.django_db(transaction=True)
class TestAJobWithoutADeadlineKeepsRunningOnTheSeatsOwnThread:
    def test_the_worker_is_what_it_was(self) -> None:
        with override_settings(FACTORY_JOB_DEADLINES={}):
            row = _run_on_the_seat(str(names_its_thread.enqueue().id))

        assert row.return_value == threading.current_thread().name


class TestThePushAndTeardownJobsHaveASeatDeadline:
    @pytest.mark.parametrize(
        ("job_path", "bound"),
        [
            (push_job.push_stranded_branches.module_path, 600),
            (push_job.push_interrupted_work.module_path, 600),
            (execute_teardown.module_path, 900),
        ],
    )
    def test_the_shipped_settings_name_the_job_with_a_finite_bound(self, job_path: str, bound: int) -> None:
        # The test settings leave the table out, so no job under test runs on a seat of its own.
        with override_settings(FACTORY_JOB_DEADLINES=SEAT_DEADLINES):
            seconds = seat_deadline_seconds(job_path)

        assert seconds is not None
        assert 0 < seconds <= bound

    def test_the_deadlines_are_the_ones_the_overlay_ships(self) -> None:
        assert {
            push_job.push_stranded_branches.module_path: 600.0,
            push_job.push_interrupted_work.module_path: 600.0,
            execute_teardown.module_path: 900.0,
        } == SEAT_DEADLINES
        shipped = Path(teatree.__file__).with_name("settings.py").read_text(encoding="utf-8")
        assert "\nFACTORY_JOB_DEADLINES = overlay_settings.SEAT_DEADLINES\n" in shipped

    def test_a_hung_database_drop_times_out_before_the_teardown_loses_its_seat(self) -> None:
        assert 0 < db.PG_COMMAND_TIMEOUT_SECONDS < SEAT_DEADLINES[execute_teardown.module_path]
