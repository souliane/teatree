import pytest
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase

from teatree.core.models import Session, SessionCommand, Task, Ticket
from teatree.core.models.thread_binding import NoReplayOriginError, slack_command_id
from teatree.utils.command_digest import command_digest


def test_slack_command_id_is_bounded_and_origin_qualified() -> None:
    first = slack_command_id("a" * 64, "channel-a", "1" * 64)

    assert first == slack_command_id("a" * 64, "channel-a", "1" * 64)
    assert first != slack_command_id("b" * 64, "channel-a", "1" * 64)
    assert first != slack_command_id("a" * 64, "channel-b", "1" * 64)
    assert first != slack_command_id("a" * 64, "channel-a", "2" * 64)
    assert len(first.encode()) <= 128


class TestKeptWords(TestCase):
    def _task(self, phase: str) -> Task:
        ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{phase}")
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

    def test_a_work_task_keeps_only_the_words_its_session_took(self) -> None:
        task = self._task("coding")
        SessionCommand.objects.create(command_id="sent-1", ticket=task.ticket, task=task, text="From Slack", outcome="")

        SessionCommand.keep(task, "From Slack", command_id="sent-1", outcome="accepted_current_turn")
        SessionCommand.keep(task, "Queued as the next turn", command_id="cli-2", outcome="accepted_next_turn")
        SessionCommand.keep(task, "Refused", command_id="cli-3", outcome="rejected")

        words = "\n".join(SessionCommand.words_for_the_next_run(task))
        for expected in ("sent-1", "From Slack", "cli-2", "Queued as the next turn"):
            assert expected in words
        assert "Refused" not in words
        assert SessionCommand.objects.get(command_id="sent-1").outcome == "accepted_current_turn"

    def test_a_coordinator_cannot_queue_a_turn_without_a_replay_origin(self) -> None:
        task = self._task("coordinating")
        with pytest.raises(NoReplayOriginError):
            SessionCommand.reserve(task, "Continue", "cli-5", "follow_up", queued=True)
        assert not SessionCommand.objects.filter(command_id="cli-5").exists()

    def test_an_answering_task_keeps_no_live_words(self) -> None:
        task = self._task("coordinating")

        SessionCommand.keep(task, "Answered in its thread", command_id="cli-4", outcome="accepted_current_turn")

        assert not SessionCommand.words_for_the_next_run(task)

    def test_a_retry_of_an_indeterminate_delivery_never_reserves_it_again(self) -> None:
        task = self._task("coding")
        SessionCommand.objects.create(
            task=task, ticket=task.ticket, command_id="cmd", text="Continue", outcome="unknown_delivery"
        )
        assert SessionCommand.reserve(task, "Continue", "cmd", "steer", queued=False) == "unknown_delivery"

    def test_a_prepared_coordinator_steer_can_be_taken_as_a_new_turn(self) -> None:
        task = self._task("coordinating")
        rendered = "Coordinator instructions\nContinue"
        SessionCommand.objects.create(
            task=task,
            ticket=task.ticket,
            command_id="turn",
            text="Continue",
            answer_channel="channel",
            delivery_digest=command_digest(rendered, "steer"),
        )
        assert SessionCommand.reserve(task, rendered, "turn", "follow_up", queued=True) is None
        SessionCommand.keep(task, rendered, command_id="turn", outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
        assert (
            SessionCommand.reserve(task, rendered, "turn", "follow_up", queued=True)
            == SessionCommand.QUEUED_FOR_NEXT_TURN
        )


class TestRollingUpgrade(TestCase):
    def test_the_previous_image_can_still_insert_a_command(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        state = MigrationLoader(None).project_state([("core", "0013_review_assignment_mention_dispatch")])
        previous = state.apps.get_model("core", "SessionCommand")

        command = previous.objects.create(command_id="old", ticket_id=ticket.pk, task_id=task.pk, text="Continue")

        current = SessionCommand.objects.get(pk=command.pk)
        assert (current.requester_identity, current.delivery_digest) == ("", "")
        assert not current.delivery_reserved
        assert not current.instruction_only
