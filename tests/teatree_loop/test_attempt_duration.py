import datetime as dt
from collections.abc import Callable

import pytest
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import DeferredQuestion, Session, Task, TaskAttempt, Ticket
from teatree.dash import live, sessions, ticket_detail
from teatree.loop.question_drain import _cleared_halt_questions
from teatree.loop.question_subjects import SubjectIndex
from teatree.loop.stuck_ticket_redispatch import _is_idle

type DurationHelper = Callable[[TaskAttempt], str]

_HELPERS = pytest.mark.parametrize(
    "duration",
    [
        pytest.param(live._duration, id="live-board"),
        pytest.param(ticket_detail._attempt_duration, id="ticket-page"),
        pytest.param(sessions._duration, id="sessions-page"),
    ],
)


def _task(*, admitted_at: dt.datetime | None, claimed_at: dt.datetime | None = None) -> Task:
    ticket = Ticket.objects.create(
        issue_url="https://gitlab.com/example-group/tooling/billingapi/-/work_items/19", overlay="t3-teatree"
    )
    session = Session.objects.create(ticket=ticket, agent_id="coder")
    task = Task.objects.create(ticket=ticket, session=session, phase="coding")
    # An update, because creating the task admits it now through core's post-save dispatch.
    Task.objects.filter(pk=task.pk).update(admitted_at=admitted_at, claimed_at=claimed_at)
    task.refresh_from_db()
    return task


def _attempt(task: Task, *, ended_at: dt.datetime) -> TaskAttempt:
    attempt = TaskAttempt.objects.create(task=task, ended_at=ended_at, exit_code=0)
    return TaskAttempt.objects.with_previous_end().select_related("task").get(pk=attempt.pk)


@pytest.mark.django_db
class TestAnAttemptLastsFromItsTasksAdmission:
    @_HELPERS
    def test_a_finished_run_counts_from_its_admission(self, duration: DurationHelper) -> None:
        now = timezone.now()

        attempt = _attempt(_task(admitted_at=now - dt.timedelta(minutes=12)), ended_at=now)

        assert duration(attempt) == "12m"

    @_HELPERS
    def test_a_retry_counts_from_the_end_of_the_previous_attempt(self, duration: DurationHelper) -> None:
        now = timezone.now()
        task = _task(admitted_at=now - dt.timedelta(minutes=30))
        first = _attempt(task, ended_at=now - dt.timedelta(minutes=5))

        retry = _attempt(task, ended_at=now)

        assert (duration(first), duration(retry)) == ("25m", "5m")

    @_HELPERS
    def test_an_attempt_recorded_before_this_change_reads_its_real_duration(self, duration: DurationHelper) -> None:
        ended = timezone.now() - dt.timedelta(days=3)
        attempt = _attempt(_task(admitted_at=ended - dt.timedelta(minutes=40)), ended_at=ended)
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=ended)

        assert duration(TaskAttempt.objects.with_previous_end().select_related("task").get(pk=attempt.pk)) == "40m"

    @_HELPERS
    def test_a_readmission_after_the_attempt_ended_leaves_the_previous_end(self, duration: DurationHelper) -> None:
        now = timezone.now()
        task = _task(admitted_at=now)
        _attempt(task, ended_at=now - dt.timedelta(minutes=20))

        attempt = _attempt(task, ended_at=now - dt.timedelta(minutes=10))

        assert duration(attempt) == "10m"


class TestTheLoopsStillReadTheInsertTime(TestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        two_hours_ago = self.now - dt.timedelta(hours=2)
        self.task = _task(admitted_at=two_hours_ago, claimed_at=two_hours_ago)
        self.attempt = _attempt(self.task, ended_at=self.now)

    def test_a_finished_attempt_without_a_measured_launch_starts_by_its_end(self) -> None:
        assert TaskAttempt.objects.get(pk=self.attempt.pk).started_at == self.now

    def test_an_explicit_launch_after_completion_cannot_make_a_negative_run(self) -> None:
        attempt = TaskAttempt.objects.create(
            task=self.task, started_at=self.now + dt.timedelta(seconds=3), ended_at=self.now
        )
        attempt.refresh_from_db()

        assert attempt.started_at == attempt.ended_at == self.now

    def test_finishing_a_stale_attempt_preserves_the_measured_start_and_each_requested_field(self) -> None:
        measured = self.now - dt.timedelta(minutes=5)
        TaskAttempt.objects.filter(pk=self.attempt.pk).update(started_at=measured)
        self.attempt.ended_at = self.now - dt.timedelta(minutes=1)
        self.attempt.exit_code = 7
        self.attempt.save(update_fields=iter(("exit_code", "ended_at")))

        saved = TaskAttempt.objects.get(pk=self.attempt.pk)
        assert saved.started_at == measured
        assert saved.ended_at == self.attempt.ended_at
        assert saved.exit_code == 7

    def test_bulk_writes_preserve_the_end_and_keep_the_start_in_order(self) -> None:
        later = self.now + dt.timedelta(seconds=1)
        TaskAttempt.objects.filter(pk=self.attempt.pk).update(started_at=later)
        self.attempt.refresh_from_db()
        assert self.attempt.started_at == self.attempt.ended_at == self.now

        [inserted] = TaskAttempt.objects.bulk_create([TaskAttempt(task=self.task, started_at=later, ended_at=self.now)])
        inserted.refresh_from_db()
        assert inserted.started_at == inserted.ended_at == self.now

    def test_previous_worker_can_finish_before_writing_its_measured_start(self) -> None:
        previous = MigrationLoader(None).project_state([("core", "0005_self_repair_start_source")])
        previous_attempt = previous.apps.get_model("core", "TaskAttempt")
        finished = previous_attempt.objects.create(task_id=self.task.pk, ended_at=self.now)
        finished.refresh_from_db()
        assert finished.started_at == finished.ended_at == self.now

        launch = self.now - dt.timedelta(minutes=1)
        previous_attempt.objects.filter(pk=finished.pk).update(started_at=launch)
        assert TaskAttempt.objects.get(pk=finished.pk).started_at == launch

    def test_a_late_park_poll_never_moves_the_last_observed_end_backwards(self) -> None:
        reason = "limit_parked: awaiting a reset"
        first = TaskAttempt.objects.create(task=self.task, error=reason, ended_at=self.now)
        repeated = TaskAttempt.objects.create(task=self.task, error=reason, ended_at=self.now - dt.timedelta(minutes=1))

        assert repeated.pk == first.pk
        assert repeated.ended_at == self.now
        assert repeated.park_repeats == 1

    def test_a_run_that_just_finished_keeps_its_ticket_active_for_stuck_redispatch(self) -> None:
        assert _is_idle(self.task.ticket, now=self.now, threshold_hours=1) is False

    def test_a_success_finishing_after_a_halt_question_clears_it(self) -> None:
        failed = TaskAttempt.objects.create(task=self.task, ended_at=self.now, exit_code=1, error="crash")
        TaskAttempt.objects.filter(pk=failed.pk).update(started_at=self.now - dt.timedelta(minutes=10))
        _attempt(self.task, ended_at=self.now)
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        question = DeferredQuestion(pk=1, question="halted", created_at=self.now - dt.timedelta(minutes=5))
        index = SubjectIndex(
            marker_tickets={},
            parked_task_tickets={},
            halt_marker_tickets={question.pk: self.task.ticket.pk},
            session_tickets={},
            ticket_states={},
            ticket_pr_states={},
        )

        assert _cleared_halt_questions([question], index) == frozenset({question.pk})
