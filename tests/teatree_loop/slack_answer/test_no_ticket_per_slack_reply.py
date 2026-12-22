# test-path: cross-cutting — drives the Slack cycle through the loop, the agents' reply post and the core models.
"""A Slack message never creates a ticket; each answer goes to the thread of the message that asked it.

Every conversation runs on one standing row per phase and person. What a message asked, and where its answer
goes, lives on its own task, so threads sharing the row never answer into each other.
"""

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.owner_answer import post_owner_answer
from teatree.core.answering.work_item_filing import file_work_item
from teatree.core.models import DmContext, OperatorIdentity, PendingChatInjection, Session, Task, ThreadBinding, Ticket
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.utils.standing_conversation import factory_row_anchor
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_channel import OWNER_SLACK_ID
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend, _cycle, _say

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

NO_LIVE_SESSION = patch(
    "teatree.loop.slack_answer.session_routing.LiveClient",
    return_value=Mock(unreachable={}, sessions=Mock(return_value=[])),
)
_WORK_URL = "https://github.com/souliane/teatree/issues/77"


def _in_thread(backend: RecordingBackend, text: str, ts: str, thread: str, *, user: str = OWNER_SLACK_ID) -> None:
    _say(text, ts, thread=thread, user=user)
    backend.message_meta[ts] = {"ts": ts, "thread_ts": thread}


def _finish_every_task() -> None:
    Task.objects.filter(status__in=Task.Status.active()).update(status=Task.Status.COMPLETED)


def _answer_lands_in(task: Task) -> str:
    backend = RecordingBackend()
    with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
        assert post_owner_answer(task, "the answer")
    ((_channel, ts, _text),) = backend.replies
    return ts


def _operator(handle: str) -> None:
    user = get_user_model().objects.create_superuser(username=handle, email="", password=None)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=handle)


def _work(summary: str) -> InboundReading:
    return InboundReading(
        intent=InboundIntent.INSTRUCTION, answerable=False, work_summary=summary, source=ReadingSource.MODEL
    )


class TestTheOwnersMessagesCreateNoTicket:
    def test_a_first_dm_an_old_conversation_and_a_reply_in_an_untied_thread_share_one_row(self) -> None:
        backend = RecordingBackend()
        _say("first", "100.0")
        _cycle(backend)
        _finish_every_task()
        Task.objects.update(created_at=timezone.now() - timedelta(hours=7))
        _say("much later", "200.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        _finish_every_task()
        _in_thread(backend, "about that old message", "301.0", "299.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        tasks = list(Task.objects.order_by("pk"))
        assert len(tasks) == 3
        assert Ticket.objects.count() == 1, "a Slack message minted a ticket"
        assert {task.ticket_id for task in tasks} == {Ticket.objects.get().pk}
        assert [task.slack_origin["slack_ts"] for task in tasks] == ["100.0", "200.0", "299.0"]
        assert set(ThreadBinding.objects.values_list("thread_ts", flat=True)) == {"100.0", "200.0", "299.0"}

    def test_twenty_messages_still_make_one_row(self) -> None:
        backend = RecordingBackend()
        for index in range(20):
            _say(f"message {index}", f"{1000 + index}.0")
            with NO_LIVE_SESSION:
                _cycle(backend)
            _finish_every_task()

        assert Task.objects.count() == 20
        assert Ticket.objects.count() == 1


class TestEachAnswerGoesUnderItsOwnMessage:
    def test_a_second_top_level_message_continues_the_conversation_but_is_answered_under_itself(self) -> None:
        backend = RecordingBackend()
        _say("are you in charge?", "100.0")
        _cycle(backend)
        _finish_every_task()
        _say("check all running agents", "200.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        first, second = Task.objects.order_by("pk")
        assert second.parent_task_id == first.pk, "the coordinator lost the conversation"
        assert _answer_lands_in(first) == "100.0"
        assert _answer_lands_in(second) == "200.0", "the answer went under another message"
        assert "Slack thread ts (use as `thread_ref`): 200.0" in coordinating_phase_lines(second)

    def test_a_later_message_never_moves_an_earlier_tasks_answer(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _cycle(backend)
        thread_a = Task.objects.get()
        Task.objects.filter(pk=thread_a.pk).update(status=Task.Status.CLAIMED)
        _in_thread(backend, "thread B", "201.0", "200.0")
        _finish_every_task()

        with NO_LIVE_SESSION:
            _cycle(backend)

        thread_b = Task.objects.exclude(pk=thread_a.pk).get()
        assert _answer_lands_in(Task.objects.get(pk=thread_a.pk)) == "100.0"
        assert _answer_lands_in(thread_b) == "200.0"


class TestThreadsSharingTheRowNeverCross:
    def test_a_message_in_another_thread_is_never_steered_into_the_running_session(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _cycle(backend)
        live = Task.objects.get()
        _in_thread(backend, "thread B", "201.0", "200.0")
        client = Mock(unreachable={})
        client.sessions.return_value = [{"task": live.pk, "ticket": live.ticket_id, "state": "busy", "steerable": True}]

        with patch("teatree.loop.slack_answer.session_routing.LiveClient", return_value=client):
            report = _cycle(backend)

        client.steer.assert_not_called()
        client.follow_up.assert_not_called()
        assert report.steered == 0

    def test_a_message_in_another_thread_waits_until_the_unstarted_task_finishes(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _cycle(backend)
        waiting = Task.objects.get()
        Task.objects.filter(pk=waiting.pk).update(created_at=timezone.now() - timedelta(hours=3))
        _in_thread(backend, "thread B", "201.0", "200.0")

        with NO_LIVE_SESSION:
            held = _cycle(backend)
            waiting.refresh_from_db()
            assert waiting.status == Task.Status.PENDING
            assert (held.held, held.dispatched) == (1, 0)
            assert not Task.objects.filter(slack_origin__slack_ts="200.0").exists()
            Task.objects.filter(pk=waiting.pk).update(status=Task.Status.COMPLETED)
            resumed = _cycle(backend)

        assert resumed.dispatched == 1
        assert Task.objects.filter(slack_origin__slack_ts="200.0", status=Task.Status.PENDING).exists()

    def test_filing_one_threads_request_hands_over_that_thread_only(self) -> None:
        backend = RecordingBackend()
        _in_thread(backend, "thread A", "101.0", "100.0")
        _cycle(backend)
        _finish_every_task()
        _in_thread(backend, "thread B", "201.0", "200.0")
        with NO_LIVE_SESSION:
            _cycle(backend)
        thread_a = Task.objects.get(slack_origin__slack_ts="100.0")

        file_work_item(thread_a, {"existing_issue_url": _WORK_URL}, host=Mock(), repo_for=Mock())

        standing = thread_a.ticket
        work = ThreadBinding.objects.get(thread_ts="100.0").ticket
        assert work.issue_url == _WORK_URL
        assert ThreadBinding.objects.get(thread_ts="200.0").ticket_id == standing.pk
        assert Task.objects.get(pk=thread_a.pk).slack_origin["work_issue_url"] == _WORK_URL
        assert "work_issue_url" not in Task.objects.get(slack_origin__slack_ts="200.0").slack_origin


class TestATiedThreadStillWorks:
    def test_an_admins_reply_in_an_older_conversation_rows_thread_joins_the_factory_row_and_is_answered_there(
        self,
    ) -> None:
        backend = RecordingBackend()
        legacy = Ticket.objects.create(
            overlay="", issue_url=slack_conversation_anchor(channel="D1", slack_ts="50.0"), role=Ticket.Role.AUTHOR
        )
        ThreadBinding.bind(ticket=legacy, channel="D1", thread_ts="50.0")
        Task.objects.create(
            ticket=legacy,
            session=Session.objects.create(ticket=legacy, overlay=""),
            phase="coordinating",
            status=Task.Status.COMPLETED,
        )
        _in_thread(backend, "and now?", "51.0", "50.0")

        with NO_LIVE_SESSION:
            _cycle(backend)

        resumed = Task.objects.exclude(status=Task.Status.COMPLETED).get()
        assert resumed.ticket.issue_url == factory_row_anchor(overlay="", phase="coordinating")
        assert ThreadBinding.objects.get(channel="D1", thread_ts="50.0").ticket_id == legacy.pk
        assert _answer_lands_in(resumed) == "50.0"


class TestAnOperatorsMessagesCreateNoTicketEither:
    def test_the_admins_share_the_factory_coordinator_row_and_it_names_no_requester(self) -> None:
        _operator("U-alice")
        _operator("U-bob")
        for ts, text, sender, channel in (("1.0", "fix A", "U-alice", "D-alice"), ("3.0", "fix C", "U-bob", "D-bob")):
            Task.objects.update(status=Task.Status.COMPLETED)
            PendingChatInjection.record(channel=channel, slack_ts=ts, text=text, context=DmContext(user_id=sender))
            run_slack_answer_cycle(messaging_resolver=lambda _overlay: RecordingBackend(), reader=_work)

        tasks = {task.slack_origin["slack_ts"]: task for task in Task.objects.select_related("ticket")}
        assert set(tasks) == {"1.0", "3.0"}
        assert Ticket.objects.count() == 1
        assert tasks["3.0"].parent_task_id == tasks["1.0"].pk
        assert tasks["1.0"].ticket.requested_by == ""
        assert all(task.ticket.owes_no_work() and not task.ticket.is_admissible() for task in tasks.values())
