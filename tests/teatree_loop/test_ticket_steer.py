"""The words for the run of a ticket take the first route that holds them and are delivered once."""

from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.live_client import LiveDeliveryUnknownError, LiveOfflineError, LiveRefusedError
from teatree.core.models import Session, SessionCommand, Task, Ticket
from teatree.loop.ticket_steer import ATTACHED_TO_CONTEXT, Direction, queue_direction, send_direction, steer_ticket_run


class ScriptedLive:
    def __init__(self, *, fails: Exception | None = None) -> None:
        self.fails = fails
        self.rows: list[dict[str, Any]] = []
        self.sent: list[tuple[str, int, str]] = []
        self.unreachable: dict[str, str] = {}

    @staticmethod
    def workers() -> list[str]:
        return ["worker-1"]

    def sessions(self) -> list[dict[str, Any]]:
        return self.rows

    def _answer(self, verb: str, task: int, text: str) -> dict[str, Any]:
        if self.fails is not None:
            raise self.fails
        self.sent.append((verb, task, text))
        return {"outcome": "accepted_current_turn", "code": None, "accepted_at": "2026-11-27T10:00:00Z"}

    def steer(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        _ = (command_id, wait)
        return self._answer("steer", task, text)

    def follow_up(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        _ = (command_id, wait)
        return self._answer("follow_up", task, text)

    def pause(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        _ = (command_id, wait)
        return self._answer("pause", task, text)


class TicketCase(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, issue_url="https://x/-/issues/1")
        self.session = Session.objects.create(ticket=self.ticket)
        self.task = Task.objects.create(ticket=self.ticket, session=self.session, phase="coding")

    def direction(self, text: str = "words", command_id: str = "forge:1") -> Direction:
        return Direction(self.ticket.pk, self.task.pk, text, command_id)


class TestSendingToALiveSession(TicketCase):
    def test_the_session_takes_the_words_and_the_receipt_is_recorded(self) -> None:
        live = ScriptedLive()

        command = send_direction(live, self.direction(), idle=False)

        assert (command.outcome, command.accepted_at) == ("accepted_current_turn", "2026-11-27T10:00:00Z")
        assert live.sent == [("steer", self.task.pk, "words")]

    def test_a_lost_reply_keeps_the_workers_durable_acceptance(self) -> None:
        direction = self.direction()

        def accept_then_lose_reply(task: int, text: str, *, command_id: str, wait: float) -> None:
            SessionCommand.objects.filter(task_id=task, command_id=command_id).update(outcome="accepted_current_turn")
            raise LiveDeliveryUnknownError

        live = ScriptedLive()
        with patch.object(live, "steer", side_effect=accept_then_lose_reply):
            command = send_direction(live, direction, idle=False)
        assert command is not None
        command.refresh_from_db()
        assert command.outcome == "accepted_current_turn"

    def test_an_idle_session_is_followed_up_and_a_pause_is_a_pause(self) -> None:
        live = ScriptedLive()

        send_direction(live, self.direction(command_id="a"), idle=True)
        send_direction(live, self.direction(command_id="b"), idle=False, pause=True)

        assert [verb for verb, _, _ in live.sent] == ["follow_up", "pause"]

    def test_the_same_command_id_with_other_words_is_refused_and_sends_nothing(self) -> None:
        live = ScriptedLive()
        send_direction(live, self.direction("one"), idle=False)

        assert send_direction(live, self.direction("two"), idle=False) is None
        assert len(live.sent) == 1

    def test_a_settled_command_is_not_sent_again(self) -> None:
        live = ScriptedLive()
        send_direction(live, self.direction(), idle=False)

        send_direction(live, self.direction(), idle=False)

        assert len(live.sent) == 1

    def test_an_answer_that_never_came_is_recorded_unknown_and_a_refusal_is_recorded_with_its_code(self) -> None:
        unknown = send_direction(
            ScriptedLive(fails=LiveDeliveryUnknownError()), self.direction(command_id="a"), idle=False
        )
        refused = send_direction(
            ScriptedLive(fails=LiveRefusedError("turn ended", "turn_ended")), self.direction(command_id="b"), idle=False
        )

        assert unknown.outcome == "unknown_delivery"
        assert (refused.outcome, refused.code) == ("rejected", "turn_ended")

    def test_a_worker_that_is_gone_raises_and_leaves_no_command_behind(self) -> None:
        with pytest.raises(LiveOfflineError):
            send_direction(ScriptedLive(fails=LiveOfflineError("gone")), self.direction(), idle=False)

        assert not SessionCommand.objects.exists()


class TestQueueingForTheNextBrief(TicketCase):
    def test_the_command_waits_as_queued_and_the_same_id_with_other_words_is_refused(self) -> None:
        assert queue_direction(self.direction("one")).outcome == "queued"

        assert queue_direction(self.direction("two")) is None


class TestSteeringATicketRun(TicketCase):
    def steer(self, live: ScriptedLive, text: str = "words") -> str:
        with patch("teatree.loop.ticket_steer.LiveClient", return_value=live):
            return steer_ticket_run(self.ticket, text, command_id="forge:1")

    def test_a_session_that_refuses_hands_the_words_to_the_pending_task(self) -> None:
        live = ScriptedLive(fails=LiveRefusedError("turn ended", "turn_ended"))
        live.rows = [{"task": self.task.pk, "ticket": self.ticket.pk, "state": "running", "steerable": True}]
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING)
        other = Task.objects.create(ticket=self.ticket, session=self.session, phase="testing")

        outcome = self.steer(live)

        assert outcome == "queued"
        assert SessionCommand.objects.get(outcome="queued").task_id in {self.task.pk, other.pk}

    def test_a_live_acceptance_never_queues_the_same_words_for_a_pending_task(self) -> None:
        live = ScriptedLive()
        live.rows = [{"task": self.task.pk, "ticket": self.ticket.pk, "state": "running", "steerable": True}]
        Task.objects.create(ticket=self.ticket, session=self.session, phase="testing")

        assert self.steer(live) == "accepted_current_turn"
        assert not SessionCommand.objects.filter(outcome="queued").exists()

    def test_an_unconfirmed_delivery_does_not_queue_or_attach_the_same_words(self) -> None:
        live = ScriptedLive(fails=LiveDeliveryUnknownError())
        live.rows = [{"task": self.task.pk, "ticket": self.ticket.pk, "state": "running", "steerable": True}]
        Task.objects.create(ticket=self.ticket, session=self.session, phase="testing")

        assert self.steer(live) == "unknown_delivery"
        assert not SessionCommand.objects.filter(outcome="queued").exists()

    def test_a_retried_forge_event_uses_the_receipt_of_a_session_that_has_gone(self) -> None:
        live = ScriptedLive()
        live.rows = [{"task": self.task.pk, "ticket": self.ticket.pk, "state": "running", "steerable": True}]
        assert self.steer(live) == "accepted_current_turn"
        live.rows.clear()
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)
        Task.objects.create(ticket=self.ticket, session=self.session, phase="testing")

        with patch.object(live, "sessions", wraps=live.sessions) as sessions:
            outcome = self.steer(live)

        assert outcome == "accepted_current_turn"
        sessions.assert_not_called()
        assert SessionCommand.objects.count() == 1

    def test_with_no_session_and_no_pending_task_the_ticket_context_keeps_the_words_once(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)

        assert self.steer(ScriptedLive()) == ATTACHED_TO_CONTEXT
        assert self.steer(ScriptedLive()) == ATTACHED_TO_CONTEXT

        self.ticket.refresh_from_db()
        assert self.ticket.context.count("words") == 1

    def test_words_the_queue_refuses_for_another_text_fall_to_the_context(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING)
        queue_direction(self.direction("other words", "forge:1"))

        assert self.steer(ScriptedLive(), "words") == ATTACHED_TO_CONTEXT
