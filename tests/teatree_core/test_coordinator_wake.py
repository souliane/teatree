"""A finished coordinating task wakes the Slack answer cycle once, so a held message is not left to the cadence."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import Session, Task, Ticket

_WAKE = "teatree.loops.timer_reconciler.wake_slack_answer"


def _claimed(phase: str) -> Task:
    ticket = Ticket.objects.create(issue_url="https://example.com/i/1", role=Ticket.Role.AUTHOR)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    task.claim(claimed_by="test-worker")
    return task


class TestACoordinatingTaskWakesTheAnswerCycleWhenItFinishes(TestCase):
    def test_completing_it_enqueues_exactly_one_wake(self) -> None:
        task = _claimed("coordinating")

        with patch(_WAKE) as wake, self.captureOnCommitCallbacks(execute=True):
            task.complete()

        wake.enqueue.assert_called_once_with()

    def test_failing_it_enqueues_exactly_one_wake(self) -> None:
        task = _claimed("coordinating")

        with patch(_WAKE) as wake, self.captureOnCommitCallbacks(execute=True):
            task.fail(reason="harness_crash", by_holder=True)

        wake.enqueue.assert_called_once_with()

    def test_claiming_it_wakes_nothing(self) -> None:
        with patch(_WAKE) as wake, self.captureOnCommitCallbacks(execute=True):
            _claimed("coordinating")

        wake.enqueue.assert_not_called()

    def test_a_task_of_another_phase_wakes_nothing(self) -> None:
        task = _claimed("coding")

        with patch(_WAKE) as wake, self.captureOnCommitCallbacks(execute=True):
            task.complete()

        wake.enqueue.assert_not_called()

    def test_a_save_that_leaves_the_status_alone_wakes_nothing(self) -> None:
        task = _claimed("coordinating")
        with self.captureOnCommitCallbacks(execute=True):
            task.complete()

        with patch(_WAKE) as wake, self.captureOnCommitCallbacks(execute=True):
            task.save(update_fields=["result_artifact_path"])

        wake.enqueue.assert_not_called()
