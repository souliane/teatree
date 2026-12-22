# test-path: cross-cutting — drives the Slack cycle through the loop, the agents' stop and the core models.
"""Stop cannot be swallowed or leak across conversations; each thread runs one session at a time."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import httpx
import pytest
from django.utils import timezone

from teatree.core.models import (
    DmContext,
    PendingChatInjection,
    Session,
    SessionCommand,
    Task,
    TaskAttempt,
    ThreadBinding,
    Ticket,
)
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer.coalescing import _Unit
from teatree.loop.slack_answer.coordinator_conversation import (
    RETIRED_NOTE,
    is_coordinator_conversation,
    recent_dm_conversation,
)
from teatree.loop.slack_answer.coordinator_route import start_coordinator_task
from teatree.loop.slack_answer.orchestration import COORDINATING_PHASE, WorkOrigin, dispatch_work
from teatree.loop.slack_answer.stop_queue import drop_waiting_messages
from teatree.types import RawAPIDict
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_channel import OWNER_SLACK_ID
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend, _cycle, _say

if TYPE_CHECKING:
    from teatree.loop.slack_answer.cycle import SlackAnswerReport

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

NO_LIVE_SESSION = patch(
    "teatree.loop.slack_answer.session_routing.LiveClient",
    return_value=Mock(unreachable={}, sessions=Mock(return_value=[])),
)


def _in_thread(backend: RecordingBackend, text: str, ts: str, thread: str) -> PendingChatInjection:
    row = _say(text, ts, thread=thread)
    backend.message_meta[ts] = {"ts": ts, "thread_ts": thread}
    return row


class _RetirementFailureBackend(RecordingBackend):
    def __init__(self, failure: RawAPIDict | Exception) -> None:
        super().__init__()
        self.failure = failure

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        if text == RETIRED_NOTE:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        return super().post_reply(channel=channel, ts=ts, text=text)


def _finish_every_task() -> None:
    Task.objects.filter(status__in=Task.Status.active()).update(status=Task.Status.COMPLETED)


class TestStopCannotBeSwallowed:
    def test_a_stop_sent_right_after_another_message_is_a_stop_not_a_line_of_that_message(self) -> None:
        backend = RecordingBackend()
        _say("merge everything now", "100.0")
        _say("stop", "101.0")

        report: SlackAnswerReport = _cycle(backend)

        assert report.stopped == 1
        assert not Task.objects.filter(execution_reason__contains="stop").exists()
        assert backend.reactions[-1][2] == "octagonal_sign"

    def test_a_stop_in_the_middle_of_a_burst_halts_what_the_first_message_started(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        started = Task.objects.get()
        _say("second", "101.0")
        _say("stop", "102.0")

        report: SlackAnswerReport = _cycle(backend)

        started.refresh_from_db()
        assert report.stopped == 1
        assert started.status == Task.Status.FAILED

    def test_stop_wins_over_a_pending_card_that_would_take_it_as_an_answer(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        started = Task.objects.get()
        _say("stop", "101.0")

        with patch(
            "teatree.loop.slack_answer.cycle.bind_reply", side_effect=AssertionError("stop is not a card answer")
        ):
            report: SlackAnswerReport = _cycle(backend)

        started.refresh_from_db()
        assert report.stopped == 1
        assert started.status == Task.Status.FAILED


class TestStopReachesTheOneConversation:
    def test_a_stop_in_one_thread_halts_the_coordinator_running_in_another(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _cycle(backend)
        thread_a = Task.objects.get(slack_origin__slack_ts="100.0")
        thread_b = start_coordinator_task(
            WorkOrigin(
                overlay="",
                channel="D1",
                slack_ts="200.0",
                coalesced_ts=("200.0",),
                text="thread B",
                thread_root="200.0",
                sender_id=OWNER_SLACK_ID,
            ),
            said="thread B",
        )
        thread_b.status = Task.Status.CLAIMED
        thread_b.heartbeat_at = timezone.now()
        thread_b.save(update_fields=["status", "heartbeat_at"])
        _in_thread(backend, "stop", "102.0", "100.0")

        report: SlackAnswerReport = _cycle(backend)

        thread_a.refresh_from_db()
        thread_b.refresh_from_db()
        assert report.stopped == 1
        assert thread_a.status == Task.Status.FAILED
        assert thread_b.status == Task.Status.FAILED

    def test_a_top_level_stop_halts_every_coordinator_in_that_dm(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _in_thread(backend, "thread B", "201.0", "200.0")
        _cycle(backend)
        _say("stop", "300.0")

        _cycle(backend)

        assert set(Task.objects.values_list("status", flat=True)) == {Task.Status.FAILED}


class TestADmIsOneConversation:
    def test_a_second_top_level_message_resumes_the_conversation_the_first_one_started(self) -> None:
        backend = RecordingBackend()
        _say("are you in charge?", "100.0")
        _cycle(backend)
        _finish_every_task()
        _say("check all running agents", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        first, second = Task.objects.order_by("pk")
        assert Ticket.objects.count() == 1
        assert second.parent_task_id == first.pk
        assert second.session_continuation == Task.SessionContinuation.PARENT

    def test_a_reply_under_the_second_top_level_message_joins_the_same_conversation(self) -> None:
        backend = RecordingBackend()
        _say("are you in charge?", "100.0")
        _cycle(backend)
        _finish_every_task()
        _say("check all running agents", "200.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _finish_every_task()
        _in_thread(backend, "and the PRs?", "201.0", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        assert Ticket.objects.count() == 1
        assert Task.objects.count() == 3

    def test_a_dm_seven_hours_after_the_last_turn_continues_the_same_conversation(self) -> None:
        backend = RecordingBackend()
        _say("yesterday", "100.0")
        _cycle(backend)
        _finish_every_task()
        Task.objects.update(created_at=timezone.now() - timedelta(hours=7))
        _say("what did I ask you yesterday?", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        yesterday, today = Task.objects.order_by("pk")
        assert Ticket.objects.count() == 1, "a message never mints a ticket, however old the conversation"
        assert today.parent_task_id == yesterday.pk
        assert today.session_continuation == Task.SessionContinuation.PARENT

    def test_an_admins_dm_in_another_channel_continues_the_one_conversation(self) -> None:
        backend = RecordingBackend()
        _say("here", "100.0")
        _cycle(backend)
        _finish_every_task()
        PendingChatInjection.record(
            channel="D2", slack_ts="200.0", text="there", overlay="", context=DmContext(user_id=OWNER_SLACK_ID)
        )

        with NO_LIVE_SESSION:
            _cycle(backend)

        assert Ticket.objects.count() == 1
        here, there = Task.objects.order_by("pk")
        assert there.parent_task_id == here.pk
        assert (here.slack_origin["channel"], there.slack_origin["channel"]) == ("D1", "D2")


class TestOneSessionAtATime:
    def test_a_message_waits_while_the_conversations_earlier_task_is_still_running(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        running = Task.objects.get()
        running.status = Task.Status.CLAIMED
        running.heartbeat_at = timezone.now()
        running.save(update_fields=["status", "heartbeat_at"])
        row = _in_thread(backend, "second", "101.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        row.refresh_from_db()
        assert Task.objects.count() == 1
        assert report.dispatched == 0
        assert row.loop_replied_at is None

    def test_a_session_running_for_seven_hours_still_holds_a_reply_in_its_thread(self) -> None:
        backend = RecordingBackend()
        running = _running_dm_conversation(backend)
        Task.objects.filter(pk=running.pk).update(created_at=timezone.now() - timedelta(hours=7))
        row = _in_thread(backend, "are you still on it?", "200.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        row.refresh_from_db()
        assert Task.objects.count() == 1
        assert report.held == 1
        assert row.loop_replied_at is None

    def test_the_waiting_message_resumes_the_conversation_once_the_earlier_task_has_ended(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        running = Task.objects.get()
        row = _in_thread(backend, "second", "101.0", "100.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _finish_every_task()

        with NO_LIVE_SESSION:
            _cycle(backend)

        resumed = Task.objects.exclude(pk=running.pk).get()
        assert resumed.parent_task_id == running.pk
        row.refresh_from_db()
        assert row.loop_replied_at is not None

    def test_a_refused_delivery_does_not_start_a_second_session_beside_the_running_one(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        _in_thread(backend, "still there?", "101.0", "100.0")
        client = Mock(unreachable={})
        client.sessions.return_value = [{"task": live.pk, "ticket": live.ticket_id, "state": "busy", "steerable": True}]
        client.steer.return_value = {"outcome": "rejected", "code": "turn_ended", "accepted_at": None}

        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            _cycle(backend)

        assert Task.objects.count() == 1
        assert not SessionCommand.objects.filter(outcome="rejected").exists()


def _conversation(overlay: str, channel: str, ts: str, *, phase: str = "coordinating") -> ThreadBinding:
    ticket = Ticket.objects.create(overlay=overlay, issue_url=slack_conversation_anchor(channel=channel, slack_ts=ts))
    ThreadBinding.bind(ticket=ticket, channel=channel, thread_ts=ts)
    Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket, overlay=overlay), phase=phase)
    return ThreadBinding.objects.get(ticket=ticket)


class TestWhoseConversationIsWhose:
    def test_a_dm_conversation_of_another_overlay_is_not_resumed(self) -> None:
        theirs = _conversation("another-overlay", "D1", "100.0")

        assert recent_dm_conversation("t3-teatree", "D1") is None
        assert recent_dm_conversation("another-overlay", "D1") == theirs

    def test_a_dm_conversation_in_another_channel_is_not_resumed(self) -> None:
        elsewhere = _conversation("t3-teatree", "D2", "100.0")

        assert recent_dm_conversation("t3-teatree", "D1") is None
        assert recent_dm_conversation("t3-teatree", "D2") == elsewhere

    def test_a_work_tickets_thread_is_not_a_coordinator_conversation(self) -> None:
        work = _conversation("t3-teatree", "D1", "100.0", phase="coding")
        coordinator = _conversation("t3-teatree", "D1", "200.0")

        assert is_coordinator_conversation(work) is False
        assert is_coordinator_conversation(coordinator) is True


def _running_dm_conversation(backend: RecordingBackend) -> Task:
    """A conversation the owner opened with a top-level DM message, whose coordinator task is running."""
    _say("look at the webhooks", "100.0")
    _cycle(backend)
    running = Task.objects.get()
    Task.objects.filter(pk=running.pk).update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now())
    return running


def _running_conversation(backend: RecordingBackend, thread: str = "100.0") -> Task:
    _in_thread(backend, "first", "101.0", thread)
    _cycle(backend)
    running = Task.objects.get(slack_origin__slack_ts=thread)
    Task.objects.filter(pk=running.pk).update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now())
    return running


class TestAStopDropsWhatWasWaiting:
    def test_the_messages_waiting_behind_the_running_session_are_dropped_and_the_owner_is_told(self) -> None:
        backend = RecordingBackend()
        running = _running_conversation(backend)
        _in_thread(backend, "and also this", "102.0", "100.0")
        _in_thread(backend, "and that", "103.0", "100.0")
        _in_thread(backend, "stop", "104.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        running.refresh_from_db()
        assert running.status == Task.Status.FAILED
        assert not PendingChatInjection.loop_unreplied().exists()
        assert [text for _c, _t, text in backend.replies] == ["Stopped 1 task and dropped 2 waiting messages."]

    def test_messages_in_other_threads_wait_and_a_stop_in_one_of_them_halts_the_one_session(self) -> None:
        backend = RecordingBackend()
        running = _running_conversation(backend)
        _in_thread(backend, "thread B", "201.0", "200.0")
        _in_thread(backend, "thread C", "301.0", "300.0")
        with NO_LIVE_SESSION:
            beside: SlackAnswerReport = _cycle(backend)
        _in_thread(backend, "stop", "202.0", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        running.refresh_from_db()
        assert (beside.held, beside.dispatched) == (2, 0)
        assert running.status == Task.Status.FAILED
        assert backend.replies == [("D1", "200.0", "Stopped 1 task and dropped 1 waiting message.")]

    def test_no_new_session_starts_after_the_stop(self) -> None:
        backend = RecordingBackend()
        _running_conversation(backend)
        _in_thread(backend, "and also this", "102.0", "100.0")
        _in_thread(backend, "stop", "103.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)
            _cycle(backend)

        assert not Task.objects.filter(status__in=Task.Status.active()).exists()

    def test_a_message_sent_after_the_stop_is_answered_normally(self) -> None:
        backend = RecordingBackend()
        _running_conversation(backend)
        _in_thread(backend, "stop", "102.0", "100.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _in_thread(backend, "now something else", "103.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        assert report.dispatched == 1
        assert Task.objects.filter(status=Task.Status.PENDING).count() == 1

    def test_a_stop_does_not_drop_a_reply_waiting_in_another_thread_and_it_starts_the_next_session(self) -> None:
        backend = RecordingBackend()
        running = _running_conversation(backend)
        _in_thread(backend, "other thread", "202.0", "200.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _in_thread(backend, "stop", "102.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)
        running.refresh_from_db()
        assert running.status == Task.Status.FAILED
        assert PendingChatInjection.objects.get(slack_ts="202.0").loop_replied_at is None

        with NO_LIVE_SESSION:
            _cycle(backend)
        assert Task.objects.filter(slack_origin__slack_ts="200.0", status=Task.Status.PENDING).exists()

    def test_a_top_level_message_beside_a_running_conversation_waits_and_a_stop_ends_the_session(self) -> None:
        backend = RecordingBackend()
        running = _running_dm_conversation(backend)
        _say("and the factory too", "101.0")
        with NO_LIVE_SESSION:
            beside: SlackAnswerReport = _cycle(backend)
        _in_thread(backend, "stop", "102.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)
            _cycle(backend)

        running.refresh_from_db()
        assert (beside.held, beside.dispatched) == (1, 0)
        assert running.status == Task.Status.FAILED
        assert not PendingChatInjection.loop_unreplied().exists()
        assert not Task.objects.filter(status__in=Task.Status.active()).exists()

    def test_a_stop_in_the_thread_drops_a_top_level_message_that_arrived_in_the_same_burst(self) -> None:
        backend = RecordingBackend()
        _running_dm_conversation(backend)
        _say("and the factory too", "101.0")
        _in_thread(backend, "stop", "102.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)
            _cycle(backend)

        assert not PendingChatInjection.loop_unreplied().exists()
        assert not Task.objects.filter(status__in=Task.Status.active()).exists()

    def test_a_stop_in_an_old_thread_halts_the_newer_running_conversation_and_leaves_its_waiting_reply(
        self,
    ) -> None:
        backend = RecordingBackend()
        old = _running_dm_conversation(backend)
        Task.objects.filter(pk=old.pk).update(status=Task.Status.COMPLETED)
        _say("something new", "101.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        newer = Task.objects.exclude(pk=old.pk).get()
        Task.objects.filter(pk=newer.pk).update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now())
        _in_thread(backend, "and more on that", "102.0", "101.0")
        with NO_LIVE_SESSION:
            held: SlackAnswerReport = _cycle(backend)
        _in_thread(backend, "stop", "103.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        newer.refresh_from_db()
        assert held.held == 1
        assert newer.status == Task.Status.FAILED
        assert PendingChatInjection.loop_unreplied().filter(slack_ts="102.0").exists()

    def test_a_stop_in_the_thread_drops_the_top_level_message_and_not_the_one_waiting_in_another_thread(self) -> None:
        backend = RecordingBackend()
        _running_dm_conversation(backend)
        top_level = _say("and the factory too", "101.0")
        elsewhere = _in_thread(backend, "other thread", "101.5", "90.0")
        stop = _in_thread(backend, "stop", "102.0", "100.0")

        dropped = drop_waiting_messages(_Unit(rows=[stop]))

        top_level.refresh_from_db()
        elsewhere.refresh_from_db()
        assert dropped == 1
        assert top_level.loop_replied_at is not None
        assert elsewhere.loop_replied_at is None

    def test_a_top_level_stop_drops_what_waits_in_the_dm(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        Task.objects.update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now())
        _in_thread(backend, "while you work", "101.0", "100.0")
        _say("stop", "102.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        assert not PendingChatInjection.loop_unreplied().exists()
        assert backend.replies[-1][2] == "Stopped 1 task and dropped 1 waiting message."


class TestAStopKeepsTheConversation:
    def test_after_a_stop_that_halted_the_session_the_next_message_continues_its_conversation(self) -> None:
        backend = RecordingBackend()
        stopped = _running_dm_conversation(backend)
        _say("stop", "101.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _say("pick it up again", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        resumed = Task.objects.exclude(pk=stopped.pk).get()
        assert (resumed.parent_task_id, resumed.session_continuation) == (stopped.pk, Task.SessionContinuation.PARENT)

    def test_after_a_stop_with_nothing_running_the_next_message_continues_the_conversation(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        _finish_every_task()
        _say("stop", "101.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _say("pick it up again", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        first, resumed = Task.objects.order_by("pk")
        assert resumed.parent_task_id == first.pk

    def test_a_stopped_conversation_that_filled_its_window_still_starts_fresh(self) -> None:
        backend = RecordingBackend()
        stopped = _running_dm_conversation(backend)
        TaskAttempt.objects.create(task=stopped, exit_code=0, context_tokens=1_000_000, context_window_tokens=1_000_000)
        _say("stop", "101.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _say("pick it up again", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        fresh = Task.objects.exclude(pk=stopped.pk).get()
        assert (fresh.parent_task_id, fresh.session_continuation) == (None, Task.SessionContinuation.FRESH)

    def test_a_stop_in_an_older_thread_does_not_end_the_latest_conversation(self) -> None:
        backend = RecordingBackend()
        _say("old", "100.0")
        _cycle(backend)
        _finish_every_task()
        _say("newer", "200.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _finish_every_task()
        _in_thread(backend, "stop", "201.0", "100.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _say("still here?", "300.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        _old, newer, latest = Task.objects.order_by("pk")
        assert latest.parent_task_id == newer.pk


def _overlay_of_the_conversations(backend: RecordingBackend) -> str:
    ticket = Ticket.objects.first()
    if ticket is None:
        _say("seed", "900.0")
        _cycle(backend)
        _finish_every_task()
        ticket = Ticket.objects.get()
    return ticket.overlay


def _work_ticket_thread(backend: RecordingBackend, thread: str, *, phase: str, status: str) -> Task:
    ticket = Ticket.objects.create(overlay=_overlay_of_the_conversations(backend))
    ThreadBinding.bind(ticket=ticket, channel="D1", thread_ts=thread)
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, overlay=ticket.overlay), phase=phase, status=status
    )


class TestAStopInAWorkTicketsThread:
    def test_the_running_task_of_that_ticket_is_halted_and_the_owner_is_told(self) -> None:
        backend = RecordingBackend()
        coding = _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.CLAIMED)
        _in_thread(backend, "stop", "501.0", "500.0")

        report: SlackAnswerReport = _cycle(backend)

        coding.refresh_from_db()
        assert coding.status == Task.Status.FAILED
        assert "the owner said stop" in coding.failure_reason
        assert report.stopped == 1
        assert backend.reactions[-1][2] == "octagonal_sign"

    def test_a_stop_leaves_the_ticket_itself_where_it_was(self) -> None:
        backend = RecordingBackend()
        coding = _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.CLAIMED)
        before = coding.ticket.state
        _in_thread(backend, "stop", "501.0", "500.0")

        _cycle(backend)

        coding.ticket.refresh_from_db()
        assert coding.ticket.state == before

    def test_a_stop_in_a_work_tickets_thread_also_halts_the_coordinator_session_running_in_the_dm(self) -> None:
        backend = RecordingBackend()
        coordinator = _running_conversation(backend)
        coding = _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.CLAIMED)
        _in_thread(backend, "stop", "501.0", "500.0")

        _cycle(backend)

        coordinator.refresh_from_db()
        coding.refresh_from_db()
        assert (coordinator.status, coding.status) == (Task.Status.FAILED, Task.Status.FAILED)

    def test_another_tickets_work_is_left_running(self) -> None:
        backend = RecordingBackend()
        other = _work_ticket_thread(backend, "600.0", phase="coding", status=Task.Status.CLAIMED)
        _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.CLAIMED)
        _in_thread(backend, "stop", "501.0", "500.0")

        _cycle(backend)

        other.refresh_from_db()
        assert other.status == Task.Status.CLAIMED

    def test_a_stop_that_finds_nothing_running_does_not_claim_to_have_stopped(self) -> None:
        backend = RecordingBackend()
        _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.COMPLETED)
        _in_thread(backend, "stop", "501.0", "500.0")

        report: SlackAnswerReport = _cycle(backend)

        assert report.stopped == 0
        assert "octagonal_sign" not in [emoji for _c, _t, emoji in backend.reactions]
        assert [text for _c, _t, text in backend.replies] == ["Nothing was running here, so there was nothing to stop."]


def _card_coordinator_off_the_work_ticket(overlay: str, channel: str, thread: str) -> Task:
    reading = InboundReading(
        intent=InboundIntent.QUESTION, answerable=False, work_summary="answer the card", source=ReadingSource.HEURISTIC
    )
    return dispatch_work(
        reading=reading,
        fingerprint=f"card-reply-{thread}",
        origin=WorkOrigin(overlay, channel, f"{thread}1", (f"{thread}1",), "answer the card", thread_root=thread),
        phase=COORDINATING_PHASE,
    )


class TestAStopInACardThreadOfAWorkTicket:
    def test_the_coordinator_answering_the_card_is_halted_and_the_owner_is_not_told_nothing_ran(self) -> None:
        backend = RecordingBackend()
        coding = _work_ticket_thread(backend, "500.0", phase="coding", status=Task.Status.COMPLETED)
        coordinator = _card_coordinator_off_the_work_ticket(coding.ticket.overlay, "D1", "500.0")
        _in_thread(backend, "stop", "502.0", "500.0")

        report: SlackAnswerReport = _cycle(backend)

        coordinator.refresh_from_db()
        assert coordinator.status == Task.Status.FAILED
        assert report.stopped == 1
        assert backend.reactions[-1][2] == "octagonal_sign"
        assert backend.replies == []


class TestAnUnstartedCoordinatorTaskDoesNotWedgeTheOwner:
    def test_a_recent_unstarted_task_still_holds_the_next_message(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "first", "101.0", "100.0")
        _cycle(backend)
        _in_thread(backend, "second", "102.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        assert report.held == 1
        assert Task.objects.count() == 1

    def test_a_task_nobody_picked_up_for_hours_is_retired_and_the_next_message_gets_its_own(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "first", "101.0", "100.0")
        _cycle(backend)
        stuck = Task.objects.get()
        Task.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(hours=3))
        _in_thread(backend, "second", "102.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        stuck.refresh_from_db()
        assert stuck.status == Task.Status.FAILED
        assert "superseded" in stuck.failure_reason
        assert report.dispatched == 1
        assert Task.objects.filter(status=Task.Status.PENDING).count() == 1

    def test_a_retired_coordinator_gets_one_line_in_its_thread(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "first", "101.0", "100.0")
        _cycle(backend)
        stuck = Task.objects.get()
        Task.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(hours=3))
        _in_thread(backend, "second", "102.0", "100.0")

        with NO_LIVE_SESSION:
            _cycle(backend)
            _in_thread(backend, "third", "103.0", "100.0")
            _cycle(backend)

        assert [reply for reply in backend.replies if reply[2] == RETIRED_NOTE] == [("D1", "100.0", RETIRED_NOTE)]

    @pytest.mark.parametrize(
        "failure",
        [{"ok": False, "error": "thread_not_found"}, OSError("transport unavailable"), httpx.ReadTimeout("timeout")],
    )
    def test_a_line_that_cannot_be_posted_is_logged_and_the_next_message_still_gets_its_own_task(
        self, caplog: pytest.LogCaptureFixture, failure: RawAPIDict | Exception
    ) -> None:
        backend = _RetirementFailureBackend(failure)
        _in_thread(backend, "first", "101.0", "100.0")
        _cycle(backend)
        stuck = Task.objects.get()
        Task.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(hours=3))
        _in_thread(backend, "second", "102.0", "100.0")

        with (
            NO_LIVE_SESSION,
            caplog.at_level(logging.WARNING, logger="teatree.loop.slack_answer.coordinator_conversation"),
        ):
            report: SlackAnswerReport = _cycle(backend)

        assert report.dispatched == 1
        assert f"retirement line for task {stuck.pk} was not posted" in caplog.text

    def test_a_task_a_worker_is_running_is_never_retired_however_old(self) -> None:
        backend = RecordingBackend()
        running = _running_conversation(backend)
        Task.objects.filter(pk=running.pk).update(
            created_at=timezone.now() - timedelta(hours=3), claimed_at=timezone.now() - timedelta(hours=3)
        )
        _in_thread(backend, "second", "102.0", "100.0")

        with NO_LIVE_SESSION:
            report: SlackAnswerReport = _cycle(backend)

        running.refresh_from_db()
        assert running.status == Task.Status.CLAIMED
        assert report.held == 1
