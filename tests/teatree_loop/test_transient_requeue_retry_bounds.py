"""A retried failure kind is reopened as often as its recovery row says, then a model reads the failures."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import FAILURE_REPEAT_WINDOW, HALT_STAMP
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.repeat_failure import TRIAGE_MARKER
from teatree.loop.transient_requeue import requeue_transient_failed
from tests.factories import record_test_plan

LANDING = "landing_unverified: sweep_unpinned: no revert-sweep receipt"
CRASH = "Traceback (most recent call last):\n  File ...\nException: boom"
OUTAGE = "outage_death: the API did not answer"


class TestARetriedKindStopsAtItsBound(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="test")
        record_test_plan(self.ticket)

    def _task(self) -> Task:
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        return Task.objects.create(ticket=self.ticket, session=session, phase="coding")

    def _fail(self, task: Task, error: str, *, hours_ago: float = 0) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            TaskAttempt.objects.create(
                task=task, exit_code=1, error=error, ended_at=timezone.now() - dt.timedelta(hours=hours_ago)
            )
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)

    def _sweep(self, task: Task) -> Task:
        with self.captureOnCommitCallbacks(execute=True):
            requeue_transient_failed()
        task.refresh_from_db()
        return task

    def _triage_tasks(self) -> list[Task]:
        return list(
            Task.objects.filter(ticket=self.ticket, phase="debugging", execution_reason__startswith=TRIAGE_MARKER)
        )

    def test_the_second_landing_failure_on_one_task_is_not_requeued_and_one_triage_task_exists(self) -> None:
        task = self._task()
        self._fail(task, LANDING)
        assert self._sweep(task).status == Task.Status.PENDING
        assert self._triage_tasks() == []

        self._fail(task, f"{LANDING} on the next head")

        task = self._sweep(task)
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert len(self._triage_tasks()) == 1

    def test_the_second_harness_crash_on_one_task_is_not_requeued(self) -> None:
        task = self._task()
        self._fail(task, CRASH)
        assert self._sweep(task).status == Task.Status.PENDING

        self._fail(task, f"{CRASH} again")

        assert self._sweep(task).status == Task.Status.FAILED
        assert len(self._triage_tasks()) == 1

    def test_a_new_task_for_the_same_phase_counts_against_the_same_bound(self) -> None:
        first = self._task()
        self._fail(first, LANDING)
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        carried_on = self._task()

        self._fail(carried_on, f"{LANDING} on the next head")

        assert self._sweep(carried_on).status == Task.Status.FAILED
        assert len(self._triage_tasks()) == 1

    def test_a_failure_before_the_window_is_not_counted(self) -> None:
        task = self._task()
        self._fail(task, f"{LANDING} on the first head", hours_ago=FAILURE_REPEAT_WINDOW.total_seconds() / 3600 + 1)

        self._fail(task, f"{LANDING} on the second head")

        assert self._sweep(task).status == Task.Status.PENDING

    def test_a_second_outage_is_still_reopened_and_opens_no_triage_task(self) -> None:
        task = self._task()
        for _ in range(2):
            self._fail(task, OUTAGE)
            assert self._sweep(task).status == Task.Status.PENDING

        assert self._triage_tasks() == []
