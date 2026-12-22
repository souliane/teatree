"""The requeue sweep caps a coordinating task on the standing conversation by its failures, never its healthy turns."""

from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import FAILURE_REPEAT_WINDOW, HALT_STAMP
from teatree.core.models import Task, TaskAttempt
from teatree.core.repair_loop import max_phase_iterations
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.teatree_loop.test_transient_requeue import _add_failed_attempt, _failed_task

_CRASH = "result_error: no terminal ResultMessage"
_OUTAGE = "outage_death: unable to connect to api"


def _failed_coordinator() -> Task:
    anchor = standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="U-ADMIN")
    return _failed_task(phase="coordinating", issue_url=anchor)


class ACoordinatingTaskThatKeepsFailingIsNotRequeuedInATightLoop(TestCase):
    def _sweep(self, errors: list[str], *, healthy_turns: int = 0) -> Task:
        task = _failed_coordinator()
        for _ in range(healthy_turns):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
        for error in errors:
            _add_failed_attempt(task, error=error)
        self.reopened = requeue_transient_failed()
        task.refresh_from_db()
        return task

    def test_one_failure_is_requeued(self) -> None:
        task = self._sweep([_CRASH])

        assert (self.reopened, task.status) == (1, Task.Status.PENDING)

    def test_the_same_failure_twice_in_a_row_is_held(self) -> None:
        task = self._sweep([_CRASH, _CRASH])

        assert (self.reopened, task.status) == (0, Task.Status.FAILED)
        assert HALT_STAMP in task.execution_reason

    def test_an_outage_that_repeats_is_held_at_the_attempt_cap(self) -> None:
        task = self._sweep([_OUTAGE] * max_phase_iterations())

        assert (self.reopened, task.status) == (0, Task.Status.FAILED)
        assert HALT_STAMP in task.execution_reason

    def test_a_coordinator_whose_healthy_turns_passed_the_cap_is_requeued_on_its_first_failure(self) -> None:
        task = self._sweep([_CRASH], healthy_turns=max_phase_iterations())

        assert (self.reopened, task.status) == (1, Task.Status.PENDING)

    def test_a_coordinator_whose_old_failures_ended_in_a_healthy_turn_is_requeued_on_its_next_failure(self) -> None:
        task = _failed_coordinator()
        long_ago = timezone.now() - FAILURE_REPEAT_WINDOW * 2
        for _ in range(max_phase_iterations()):
            _add_failed_attempt(task, error=_CRASH, ended_at=long_ago)
        TaskAttempt.objects.create(task=task, ended_at=long_ago, exit_code=0)
        _add_failed_attempt(task, error=_CRASH)

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert (reopened, task.status) == (1, Task.Status.PENDING)

    def test_a_held_coordinating_task_stays_held_on_the_next_sweeps(self) -> None:
        task = self._sweep([_CRASH, _CRASH])

        assert [requeue_transient_failed() for _ in range(3)] == [0, 0, 0]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
