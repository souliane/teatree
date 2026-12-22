"""Which ticket hosts the task a Slack message starts, and which conversation a coordinator task continues."""

from datetime import timedelta

import pytest
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt, ThreadBinding, Ticket
from teatree.core.models.thread_binding import slack_command_id
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer.orchestration import (
    COORDINATING_PHASE,
    DISPATCH_PHASE,
    WorkOrigin,
    dispatch_work,
    work_fingerprint,
)
from teatree.utils.url_slug import slack_conversation_anchor

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

CHANNEL = "C0LOGS0001"
ROOT = "1800000100.000100"
READING = InboundReading(
    intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
)


def _origin(ts: str = "1800000200.000200") -> WorkOrigin:
    return WorkOrigin(
        overlay="demo",
        channel=CHANNEL,
        slack_ts=ts,
        coalesced_ts=(ts,),
        text="status?",
        thread_root=ROOT,
        sender_id="U1",
    )


def _dispatch(phase: str, ts: str = "1800000200.000200") -> Task:
    return dispatch_work(
        reading=READING, fingerprint=work_fingerprint(READING, "status?"), origin=_origin(ts), phase=phase
    )


def _bound(issue_url: str) -> Ticket:
    ticket = Ticket.objects.create(overlay="demo", issue_url=issue_url)
    ThreadBinding.bind(ticket=ticket, channel=CHANNEL, thread_ts=ROOT)
    return ticket


class TestAWorkTicketNeverHostsACoordinator:
    def test_the_task_hangs_off_the_standing_row_and_the_thread_stays_bound_to_the_work_ticket(self) -> None:
        work = _bound("https://forge.example/team/repo/-/issues/55")

        task = _dispatch(COORDINATING_PHASE)

        assert task.ticket.is_standing_conversation()
        assert ThreadBinding.objects.get().ticket == work
        assert (task.slack_answer_context()["channel"], task.slack_answer_context()["slack_ts"]) == (CHANNEL, ROOT)

    def test_a_retry_of_the_same_message_returns_the_task_it_started(self) -> None:
        _bound("https://forge.example/team/repo/-/issues/55")

        first = _dispatch(COORDINATING_PHASE)
        again = _dispatch(COORDINATING_PHASE)

        assert again == first
        assert Task.objects.count() == 1

    def test_another_message_in_the_thread_starts_its_own_task(self) -> None:
        _bound("https://forge.example/team/repo/-/issues/55")

        first = _dispatch(COORDINATING_PHASE)
        second = _dispatch(COORDINATING_PHASE, ts="1794299999.000100")

        assert second != first
        assert slack_command_id("demo", CHANNEL, "1794299999.000100") in {
            command.command_id for command in second.session_commands.all()
        }

    def test_a_conversation_row_that_already_hosts_a_coordinator_keeps_hosting_it(self) -> None:
        conversation = _bound(slack_conversation_anchor(channel=CHANNEL, slack_ts=ROOT))
        Task.objects.create(
            ticket=conversation,
            session=Session.objects.create(ticket=conversation, overlay="demo"),
            phase=COORDINATING_PHASE,
        )

        assert _dispatch(COORDINATING_PHASE).ticket == conversation

    def test_another_phase_is_still_hosted_by_the_work_ticket(self) -> None:
        work = _bound("https://forge.example/team/repo/-/issues/55")

        assert _dispatch(DISPATCH_PHASE).ticket == work


def _top_level(ts: str, *, sender: str = "U1", channel: str = "D0OWNER001") -> WorkOrigin:
    return WorkOrigin(
        overlay="demo", channel=channel, slack_ts=ts, coalesced_ts=(ts,), text="status?", sender_id=sender
    )


def _say_top_level(
    ts: str, *, phase: str = COORDINATING_PHASE, sender: str = "U1", channel: str = "D0OWNER001"
) -> Task:
    task = dispatch_work(
        reading=READING,
        fingerprint=work_fingerprint(READING, f"status? {ts}"),
        origin=_top_level(ts, sender=sender, channel=channel),
        phase=phase,
    )
    Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
    task.refresh_from_db()
    return task


_WINDOW = 1_000_000


def _carried(task: Task, tokens: int) -> None:
    TaskAttempt.objects.create(task=task, exit_code=0, context_tokens=tokens, context_window_tokens=_WINDOW)


class TestEachVerifiedUserHasOneLongLivedConversation:
    def test_a_message_a_week_later_continues_the_same_conversation(self) -> None:
        first = _say_top_level("100.0")
        Task.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(days=7))

        later = _say_top_level("200.0")

        assert later.parent_task_id == first.pk
        assert later.session_continuation == Task.SessionContinuation.PARENT

    def test_a_second_user_gets_a_conversation_of_their_own(self) -> None:
        owner = _say_top_level("100.0", sender="U1")

        colleague = _say_top_level("200.0", sender="U2")
        owner_again = _say_top_level("300.0", sender="U1")

        assert colleague.ticket != owner.ticket
        assert colleague.parent_task_id is None
        assert owner_again.parent_task_id == owner.pk

    def test_a_second_user_in_the_same_channel_never_continues_the_first_users_conversation(self) -> None:
        _say_top_level("100.0", sender="U1", channel=CHANNEL)

        colleague = _say_top_level("200.0", sender="U2", channel=CHANNEL)

        assert colleague.parent_task_id is None

    def test_another_phase_never_continues_a_conversation(self) -> None:
        _say_top_level("100.0", phase=DISPATCH_PHASE)

        later = _say_top_level("200.0", phase=DISPATCH_PHASE)

        assert later.parent_task_id is None
        assert later.session_continuation == Task.SessionContinuation.FRESH


class TestTheResumedConversationIsBoundedOnlyByItsModelWindow:
    def test_a_conversation_that_filled_its_window_starts_fresh(self) -> None:
        first = _say_top_level("100.0")
        _carried(first, _WINDOW)

        later = _say_top_level("200.0")

        assert later.parent_task_id is None
        assert later.session_continuation == Task.SessionContinuation.FRESH

    def test_a_conversation_far_past_150k_tokens_with_room_in_its_window_continues(self) -> None:
        first = _say_top_level("100.0")
        _carried(first, _WINDOW - 1)

        later = _say_top_level("200.0")

        assert later.parent_task_id == first.pk
