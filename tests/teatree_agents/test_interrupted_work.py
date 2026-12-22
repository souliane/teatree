"""Every run hands its checkout to the overlay while it holds it, whatever way the run ended."""

import tempfile
from pathlib import Path
from unittest import mock

import pytest
from claude_agent_sdk import ProcessError
from django.test import TestCase
from django.utils import timezone

from teatree.agents import runner
from teatree.core.models import Task, TaskAttempt, Worktree
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX
from teatree.core.worktree.occupancy import occupancy_holder
from tests._overlay_hooks import stub_overlay
from tests.factories import SessionFactory, TicketFactory, WorktreeFactory

_KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"


class TestARunHandsItsCheckoutOverWhateverWayItEnds(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ticket = TicketFactory()
        self.checkout = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: self.checkout.exists() and self.checkout.rmdir())
        self.worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(self.checkout)})
        self.task = Task.objects.create(
            ticket=self.ticket,
            session=SessionFactory(ticket=self.ticket),
            phase="coding",
            status=Task.Status.CLAIMED,
            claimed_by="worker-A",
            claimed_by_session="session-A",
        )
        self.handed_over: list[tuple[int, str]] = []
        self.attempts: list[int | None] = []

    def _keep(self, task: Task, *, attempt: TaskAttempt | None) -> None:
        self.attempts.append(attempt.pk if attempt else None)
        holder = occupancy_holder(Worktree.objects.get(pk=self.worktree.pk))
        self.handed_over.append((task.pk, holder.holder if holder else ""))

    def _dispatch(self, driver: object, *, hook: object | None = None) -> TaskAttempt:
        overlay = stub_overlay(keep_interrupted_work=hook or self._keep)
        with (
            mock.patch.object(runner, "_run_agent", driver),
            mock.patch.object(runner, "verify_task_checkout"),
            mock.patch("teatree.core.overlay_loader.get_all_overlays", return_value={"fake": overlay}),
        ):
            return runner.run_agent(self.task, phase="coding", overlay_skill_metadata=mock.Mock())

    def _recording(self, error: str, *, exit_code: int = 1) -> object:
        def run(task: Task, **_: object) -> TaskAttempt:
            return TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=exit_code, error=error)

        return run

    def test_a_killed_run_hands_its_checkout_over_while_it_still_holds_it(self) -> None:
        self._dispatch(self._recording(_KILLED))

        assert self.handed_over == [(self.task.pk, f"task:{self.task.pk}")]

    def test_a_run_that_raises_before_recording_still_hands_its_checkout_over(self) -> None:
        def killed(task: Task, **_: object) -> TaskAttempt:
            message = "Command failed with exit code -15"
            raise ProcessError(message, exit_code=-15, stderr="Check stderr")

        with pytest.raises(ProcessError):
            self._dispatch(killed)

        assert [pk for pk, _ in self.handed_over] == [self.task.pk]

    def test_a_parked_run_hands_its_checkout_over(self) -> None:
        self._dispatch(self._recording(f"{CHECKPOINT_PARKED_PREFIX}checkpoint: draining", exit_code=0))

        assert [pk for pk, _ in self.handed_over] == [self.task.pk]

    def test_a_finished_closing_phase_hands_its_checkout_over(self) -> None:
        self._dispatch(self._recording("", exit_code=0))

        assert [pk for pk, _ in self.handed_over] == [self.task.pk]

    def test_a_finished_review_hands_its_checkout_over(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(phase="reviewing")
        self.task.refresh_from_db()

        self._dispatch(self._recording("", exit_code=0))

        assert [pk for pk, _ in self.handed_over] == [self.task.pk]

    def test_an_ordinarily_failed_run_hands_its_checkout_over(self) -> None:
        self._dispatch(self._recording("missing required evidence for phase 'coding'"))

        assert [pk for pk, _ in self.handed_over] == [self.task.pk]

    def test_an_older_attempt_is_not_the_one_this_run_hands_over(self) -> None:
        TaskAttempt.objects.create(task=self.task, ended_at=timezone.now(), exit_code=1, error=_KILLED)

        attempt = self._dispatch(self._recording("missing required evidence for phase 'coding'"))

        assert self.attempts == [attempt.pk]

    def test_a_failing_hand_over_never_masks_the_runs_own_outcome(self) -> None:
        def broken(_task: Task, **_: object) -> None:
            message = "the push queue is unreachable"
            raise RuntimeError(message)

        with self.assertLogs("teatree.agents.interrupted_work", level="ERROR"):
            attempt = self._dispatch(self._recording(_KILLED), hook=broken)

        assert attempt.error == _KILLED
