import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.runner_cancel import settle_cancelled_checkout
from teatree.core.answering.appliers import apply_answered
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import DeferredQuestion, Task
from teatree.core.models.task_claim import claim_generation
from teatree.core.worktree.cancel_processes import CheckoutProcess, StopResult
from teatree.core.worktree.occupancy import acquire, task_holder_id
from teatree.core.worktree.survivor_notice import apply_stop_answer, page_surviving_checkout
from teatree.loop.owner_card_answer import answer_cards_as_owner
from teatree.loop.question_click import answer_from_click
from tests._owner_channel import admin_channel_set
from tests.factories import TaskAttemptFactory, TaskFactory, WorktreeFactory

_SURVIVOR = CheckoutProcess(pid=101, started=11, descendant=True, marker=False, writer=True)


class RunnerCancelTests(TestCase):
    def test_active_run_does_not_wait_or_signal(self) -> None:
        task = TaskFactory()
        with patch("teatree.agents.runner_cancel.wait_for_owned_checkout_processes") as wait:
            settle_cancelled_checkout(task, Path("/checkout"))
        wait.assert_not_called()

    def test_agent_cancel_waits_but_never_signals(self) -> None:
        task = TaskFactory()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "agent"})
        with (
            patch("teatree.agents.runner_cancel.wait_for_owned_checkout_processes", return_value=(_SURVIVOR,)) as wait,
            patch("teatree.agents.runner_cancel.stop_owned_writers") as stop,
        ):
            settle_cancelled_checkout(task, Path("/checkout"))
        wait.assert_called_once()
        stop.assert_not_called()

    def test_agent_cancel_records_only_descendant_writers_for_a_later_owner_answer(self) -> None:
        task = TaskFactory()
        task.claim(claimed_by="worker", claimed_by_session="session")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        attempt = TaskAttemptFactory(task=task, result={"cancel_source": "agent"})
        survivors = (
            CheckoutProcess(pid=101, started=11, descendant=True, marker=False, writer=True),
            CheckoutProcess(pid=102, started=12, descendant=False, marker=True, writer=True),
            CheckoutProcess(pid=103, started=13, descendant=True, marker=False, writer=False),
        )
        with (
            patch("teatree.agents.runner_cancel.wait_for_owned_checkout_processes", return_value=survivors),
            patch("teatree.agents.runner_cancel.current_pid_namespace", return_value="pid:[1]"),
        ):
            settle_cancelled_checkout(task, Path("/checkout"))
        attempt.refresh_from_db()
        assert attempt.result["surviving_writers"] == {
            "namespace": "pid:[1]",
            "claim_generation": claim_generation(task),
            "processes": [{"pid": 101, "start_ticks": 11}],
        }

    def test_owner_cancel_stops_only_after_two_beat_wait(self) -> None:
        task = TaskFactory()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "owner"})
        with (
            patch("teatree.agents.runner_cancel.wait_for_owned_checkout_processes", return_value=(_SURVIVOR,)) as wait,
            patch("teatree.agents.runner_cancel.stop_owned_writers") as stop,
        ):
            settle_cancelled_checkout(task, Path("/checkout"))
        wait.assert_called_once()
        stop.assert_called_once_with(Path("/checkout"))

    def test_owner_cancel_never_waits_on_or_stops_a_path_holding_another_tickets_checkout(self) -> None:
        task = TaskFactory()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "owner"})
        container = Path(tempfile.mkdtemp())
        self.addCleanup(container.rmdir)
        WorktreeFactory(extra={"worktree_path": str(container / "other-ticket" / "repo")})
        with (
            patch("teatree.agents.runner_cancel.wait_for_owned_checkout_processes", return_value=(_SURVIVOR,)) as wait,
            patch("teatree.agents.runner_cancel.stop_owned_writers") as stop,
        ):
            settle_cancelled_checkout(task, container)
        wait.assert_not_called()
        stop.assert_not_called()

    def _held_checkout(self) -> tuple[Task, Path]:
        task = TaskFactory()
        task.claim(claimed_by="worker", claimed_by_session="session")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        checkout = Path(tempfile.mkdtemp())
        self.addCleanup(checkout.rmdir)
        worktree = WorktreeFactory(ticket=task.ticket, extra={"worktree_path": str(checkout)})
        acquire(worktree, holder=task_holder_id(task), holder_session="session")
        TaskAttemptFactory(
            task=task,
            result={
                "cancel_source": "agent",
                "surviving_writers": {
                    "namespace": "pid:[1]",
                    "claim_generation": claim_generation(task),
                    "processes": [{"pid": 101, "start_ticks": 11}],
                },
            },
        )
        return task, checkout

    def _stops_the_captured_writer_once_after(self, answer: Callable[[DeferredQuestion], object]) -> None:
        task, checkout = self._held_checkout()
        page_surviving_checkout(task, holder_session="session")
        card = DeferredQuestion.objects.get(dedupe_marker=f"checkout-exit-held:{task.pk}:session")

        with patch(
            "teatree.core.worktree.survivor_notice.stop_recorded_writers", return_value=StopResult(stopped=(101,))
        ) as stop:
            assert answer(card)
            assert apply_answered() == 0

        stop.assert_called_once_with(checkout, ((101, 11),), "pid:[1]")

    def test_an_admin_answer_given_with_no_chat_stops_the_captured_writer_once(self) -> None:
        self._stops_the_captured_writer_once_after(
            lambda card: answer_cards_as_owner([card.pk], "Stop verified writers").answered
        )

    def test_the_owner_s_tap_in_chat_stops_the_captured_writer_once(self) -> None:
        def tap(card: DeferredQuestion) -> bool:
            assert card.mark_mirrored(channel="D0DEMOOWNER", slack_ts="1800000000.000400")
            backend = MagicMock(user_id="U0DEMOOWNER")
            backend.update_message.return_value = {"ok": True}
            option = {"action_id": "owner-question-option-2", "value": "2", "text": {"text": "Stop verified writers"}}
            click = {
                "type": "block_actions",
                "user": {"id": "U0DEMOOWNER"},
                "channel": {"id": card.slack_channel},
                "message": {"ts": card.slack_ts},
                "actions": [option],
            }
            with admin_channel_set():
                return answer_from_click(click, backend=backend)

        self._stops_the_captured_writer_once_after(tap)

    def test_owner_answer_stops_only_the_captured_writer_for_the_held_checkout(self) -> None:
        task, checkout = self._held_checkout()
        question = DeferredQuestion.objects.create(
            question="Should the verified child writers be stopped?",
            dedupe_marker=f"checkout-exit-held:{task.pk}:session",
            answer_text="Stop verified writers",
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        )
        with (
            patch(
                "teatree.core.worktree.survivor_notice.stop_recorded_writers", return_value=StopResult(stopped=(101,))
            ) as stop,
        ):
            assert apply_stop_answer(question) == StopResult(stopped=(101,))
        stop.assert_called_once_with(checkout, ((101, 11),), "pid:[1]")

        question.resolved_via = DeferredQuestion.ResolvedVia.AGENT
        with patch("teatree.core.worktree.survivor_notice.stop_recorded_writers") as stop:
            assert apply_stop_answer(question) == StopResult()
        stop.assert_not_called()

    def test_owner_answer_does_not_stop_a_writer_captured_by_an_older_claim(self) -> None:
        task = TaskFactory()
        task.claim(claimed_by="worker", claimed_by_session="session")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        checkout = Path(tempfile.mkdtemp())
        self.addCleanup(checkout.rmdir)
        worktree = WorktreeFactory(ticket=task.ticket, extra={"worktree_path": str(checkout)})
        acquire(worktree, holder=task_holder_id(task), holder_session="session")
        TaskAttemptFactory(
            task=task,
            result={
                "cancel_source": "agent",
                "surviving_writers": {
                    "namespace": "pid:[1]",
                    "claim_generation": "older claim",
                    "processes": [{"pid": 101, "start_ticks": 11}],
                },
            },
        )
        question = DeferredQuestion.objects.create(
            question="Should the verified child writers be stopped?",
            dedupe_marker=f"checkout-exit-held:{task.pk}:session",
            answer_text="Stop verified writers",
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        )
        with patch("teatree.core.worktree.survivor_notice.stop_recorded_writers") as stop:
            assert apply_stop_answer(question) == StopResult()
        stop.assert_not_called()
