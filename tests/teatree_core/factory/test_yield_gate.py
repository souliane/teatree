"""A collapsed yield stops every phase but an owner's answer from starting."""

from contextlib import AbstractContextManager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.test import TestCase, override_settings

import teatree.core.overlay_loader as overlay_loader_mod
from teatree.core import agent_runner as agent_runner_mod
from teatree.core.factory.yield_gate import yield_collapse_denial
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.thread_binding import SessionCommand, slack_command_id
from teatree.core.signals import _auto_enqueue_task
from teatree.core.tasks import execute_task
from teatree.utils.url_slug import slack_conversation_anchor
from tests.factories import TaskFactory
from tests.teatree_core.test_tasks import _MOCK_OVERLAY, IMMEDIATE_BACKEND


class TestYieldCollapseGate(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.ticket = Ticket.objects.create(overlay="test")
        self.session = Session.objects.create(ticket=self.ticket, overlay="test")
        overlays = patch.object(overlay_loader_mod, "_discover_overlays", return_value=_MOCK_OVERLAY)
        overlays.start()
        self.addCleanup(overlays.stop)

    def _collapse_the_yield(self) -> None:
        for _ in range(2):
            TaskFactory(status=Task.Status.COMPLETED)
        for _ in range(21):
            TaskAttempt.objects.create(
                task=TaskFactory(status=Task.Status.FAILED), exit_code=1, input_tokens=900, output_tokens=900
            )

    def _pending(self, phase: str) -> Task:
        return Task.objects.create(ticket=self.ticket, session=self.session, status=Task.Status.PENDING, phase=phase)

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_review_does_not_start_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        review = self._pending("reviewing")
        runner = MagicMock()

        with patch.object(agent_runner_mod, "get_agent_runner", return_value=runner):
            result = execute_task.func(review.pk, review.phase)

        review.refresh_from_db()
        runner.assert_not_called()
        assert str(result["skipped"]).startswith("yield collapsed (2/23 terminal tasks completed)")
        assert review.status == Task.Status.PENDING

    def _lane(self, *, requested_by: str, anchor: str = "", phase: str = "answering") -> Task:
        self._lanes = getattr(self, "_lanes", 0) + 1
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url=anchor or slack_conversation_anchor(channel="D1", slack_ts=f"1.{self._lanes}"),
            requested_by=requested_by,
        )
        session = Session.objects.create(ticket=ticket, overlay="test")
        return Task.objects.create(ticket=ticket, session=session, status=Task.Status.PENDING, phase=phase)

    @staticmethod
    def _owned_by(slack_id: str) -> AbstractContextManager[object]:
        return patch(
            "teatree.core.factory.yield_gate.messaging_from_overlay", return_value=SimpleNamespace(user_id=slack_id)
        )

    def _denial(self, task: Task) -> str | None:
        with self._owned_by("UOWNER"):
            return yield_collapse_denial(task)

    @override_settings(**IMMEDIATE_BACKEND)
    def test_an_owner_answer_still_starts_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        answer = self._lane(requested_by="slack:UOWNER")

        with (
            self._owned_by("UOWNER"),
            patch.object(agent_runner_mod, "get_agent_runner", return_value=MagicMock()),
        ):
            result = execute_task.func(answer.pk, answer.phase)

        assert not str(result.get("skipped", "")).startswith("yield collapsed")
        answer.refresh_from_db()
        assert answer.status != Task.Status.PENDING

    def test_the_owners_coordinator_lane_is_allowed_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()

        assert self._denial(self._lane(requested_by="slack:UOWNER", phase="coordinating")) is None

    def test_a_strangers_coordinator_lane_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()

        assert self._denial(self._lane(requested_by="slack:USTRANGER", phase="coordinating")) is not None

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_strangers_forge_comment_answer_does_not_start_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        stranger = self._pending("answering")
        runner = MagicMock()

        with patch.object(agent_runner_mod, "get_agent_runner", return_value=runner):
            result = execute_task.func(stranger.pk, stranger.phase)

        runner.assert_not_called()
        assert str(result["skipped"]).startswith("yield collapsed")

    def test_a_bound_thread_follow_up_is_allowed_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        follow_up = self._pending("answering")
        SessionCommand.objects.create(
            command_id=slack_command_id("test", "D1", "9.9"),
            ticket=self.ticket,
            task=follow_up,
            text="and the second one?",
            outcome="queued_followup",
        )

        assert self._denial(follow_up) is None

    def test_a_registered_operators_lane_is_allowed_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        user = get_user_model().objects.create_user("operator", is_superuser=True, is_staff=True)
        OperatorIdentity.objects.create(user=user, platform="slack", handle="UOPERATOR")

        assert self._denial(self._lane(requested_by="slack:UOPERATOR")) is None

    def test_a_deactivated_operators_lane_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        user = get_user_model().objects.create_user("former", is_superuser=True, is_active=False)
        OperatorIdentity.objects.create(user=user, platform="slack", handle="UFORMER")

        assert self._denial(self._lane(requested_by="slack:UFORMER")) is not None

    def test_a_lane_without_a_recorded_requester_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()

        assert self._denial(self._lane(requested_by="")) is not None

    def test_a_lane_requested_by_a_stranger_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()

        assert self._denial(self._lane(requested_by="slack:USTRANGER")) is not None

    def test_the_owners_id_on_another_platform_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()

        assert self._denial(self._lane(requested_by="github:UOWNER")) is not None

    def test_the_owners_key_on_a_forge_ticket_is_denied_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        forge_lane = self._lane(requested_by="slack:UOWNER", anchor="answer://event/42")

        assert self._denial(forge_lane) is not None

    def test_an_overlay_without_a_configured_owner_denies_the_lane_while_the_yield_is_collapsed(self) -> None:
        self._collapse_the_yield()
        lane = self._lane(requested_by="slack:UOWNER")

        with self._owned_by(""):
            assert yield_collapse_denial(lane) is not None

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_review_starts_once_enough_work_completed(self) -> None:
        for _ in range(6):
            TaskFactory(status=Task.Status.COMPLETED)
        review = self._pending("reviewing")

        with patch.object(agent_runner_mod, "get_agent_runner", return_value=MagicMock()):
            result = execute_task.func(review.pk, review.phase)

        assert not str(result.get("skipped", "")).startswith("yield collapsed")
