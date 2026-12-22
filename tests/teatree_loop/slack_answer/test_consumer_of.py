"""The consumer of a Slack message is chosen in code, in the spec's order, before any reader is asked."""

from unittest.mock import Mock, patch

import pytest

from teatree.core.models import DmContext, PendingChatInjection, Task, ThreadBinding, Ticket
from teatree.loop.slack_answer.coalescing import _coalesce
from teatree.loop.slack_answer.consumer import Consumer, consumer_of
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.types import AskerLevel
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person
from tests.factories import TaskFactory
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

ADMIN, COLLEAGUE = AskerLevel.ADMIN, AskerLevel.COLLEAGUE
ROOT = "50.0"


def _unit(text: str = "hello", *, channel: str = "D1", thread: str = "", mention: bool = False, user: str = "U1"):
    row = PendingChatInjection.record(
        channel=channel,
        slack_ts="100.0",
        text=text,
        overlay="",
        context=DmContext(user_id=user, thread_ts=thread, bot_mention=mention),
    )
    assert row is not None
    [unit] = _coalesce([row])
    return unit


def _work_thread(channel: str = "D1", *, coordinator: bool = False) -> ThreadBinding:
    ticket = Ticket.objects.create(issue_url="https://forge.example/team/repo/-/issues/9")
    if coordinator:
        TaskFactory(ticket=ticket, phase="coordinating")
    return ThreadBinding.bind(ticket=ticket, channel=channel, thread_ts=ROOT)


class TestTheSpecsOrder:
    def test_an_unknown_asker_is_refused_before_anything_else_even_a_stop(self) -> None:
        unit = _unit("stop")

        assert consumer_of(unit, AskerLevel.UNKNOWN, None, about_a_card=True, mentions_bot=False) is Consumer.REFUSE

    def test_an_admins_stop_is_the_brake_even_with_a_card_open_and_a_bound_thread(self) -> None:
        unit = _unit("stop", thread=ROOT)

        assert consumer_of(unit, ADMIN, _work_thread(), about_a_card=True, mentions_bot=False) is Consumer.BRAKE

    def test_a_colleagues_stop_is_no_brake(self) -> None:
        assert (
            consumer_of(_unit("stop"), COLLEAGUE, None, about_a_card=False, mentions_bot=False) is Consumer.COORDINATOR
        )

    @pytest.mark.parametrize("level", [ADMIN, COLLEAGUE])
    def test_a_plain_message_in_a_thread_with_an_open_card_goes_to_the_card_path(self, level: AskerLevel) -> None:
        assert consumer_of(_unit(thread=ROOT), level, None, about_a_card=True, mentions_bot=False) is Consumer.CARD

    def test_a_mention_in_a_thread_with_an_open_card_goes_to_the_coordinator(self) -> None:
        unit = _unit(channel="C1", thread=ROOT, mention=True)

        assert consumer_of(unit, ADMIN, None, about_a_card=True, mentions_bot=True) is Consumer.COORDINATOR

    def test_an_admins_plain_reply_in_a_ticket_bound_thread_goes_to_the_bound_task(self) -> None:
        unit = _unit(thread=ROOT)

        assert consumer_of(unit, ADMIN, _work_thread(), about_a_card=False, mentions_bot=False) is Consumer.BOUND_TASK

    def test_an_admins_mention_in_a_ticket_bound_thread_goes_to_the_bound_task(self) -> None:
        unit = _unit(channel="C1", thread=ROOT, mention=True)

        binding = _work_thread("C1")
        assert consumer_of(unit, ADMIN, binding, about_a_card=False, mentions_bot=True) is Consumer.BOUND_TASK

    def test_a_colleagues_mention_in_a_ticket_bound_thread_stays_with_the_read_only_coordinator(self) -> None:
        unit = _unit(channel="C1", thread=ROOT, mention=True, user="U2")

        binding = _work_thread("C1")
        assert consumer_of(unit, COLLEAGUE, binding, about_a_card=False, mentions_bot=True) is Consumer.COORDINATOR

    def test_a_colleague_never_reaches_a_bound_task(self) -> None:
        unit = _unit(thread=ROOT)

        assert (
            consumer_of(unit, COLLEAGUE, _work_thread(), about_a_card=False, mentions_bot=False) is Consumer.COORDINATOR
        )

    def test_a_plain_reply_in_a_thread_the_coordinator_already_answers_goes_to_the_coordinator(self) -> None:
        unit = _unit(channel="C1", thread=ROOT)

        binding = _work_thread("C1", coordinator=True)
        assert consumer_of(unit, ADMIN, binding, about_a_card=False, mentions_bot=False) is Consumer.COORDINATOR

    def test_an_unaddressed_channel_message_is_nobodys(self) -> None:
        unit = _unit(channel="C1")

        assert consumer_of(unit, ADMIN, None, about_a_card=False, mentions_bot=False) is Consumer.NOBODY

    @pytest.mark.parametrize(
        ("channel", "mention"),
        [("D1", False), ("C1", True), ("G1", True)],
        ids=["dm", "channel-mention", "group-mention"],
    )
    def test_a_dm_or_a_mention_anywhere_goes_to_the_coordinator(self, channel: str, *, mention: bool) -> None:
        unit = _unit(channel=channel, mention=mention)

        assert consumer_of(unit, ADMIN, None, about_a_card=False, mentions_bot=mention) is Consumer.COORDINATOR


class TestNoReaderIsAskedBeforeTheConsumerIsChosen:
    @pytest.mark.parametrize("mention", [False, True])
    def test_a_non_owner_admins_dm_and_mention_start_the_coordinator_with_zero_reader_calls(
        self, *, mention: bool
    ) -> None:
        register_slack_person("U_ADMIN", superuser=True)
        reader = Mock(side_effect=AssertionError("no reader before the consumer is chosen"))
        row = PendingChatInjection.record(
            channel="C1" if mention else "D_ADMIN",
            slack_ts="100.0",
            text="what is running?",
            overlay="",
            context=DmContext(user_id="U_ADMIN", thread_ts="", bot_mention=mention),
        )
        assert row is not None

        report = run_slack_answer_cycle(
            messaging_resolver=lambda _o: RecordingBackend(user_id=OWNER_SLACK_ID), reader=reader
        )

        assert (Task.objects.get().phase, report.dispatched) == ("coordinating", 1)
        reader.assert_not_called()

    def test_an_unaddressed_channel_row_settles_with_no_task_no_reply_and_no_reader_call(self) -> None:
        reader = Mock(side_effect=AssertionError("no reader for a message nobody consumes"))
        backend = RecordingBackend(user_id=OWNER_SLACK_ID)
        row = PendingChatInjection.record(
            channel="C1", slack_ts="100.0", text="lunch?", overlay="", context=DmContext(user_id=OWNER_SLACK_ID)
        )
        assert row is not None

        run_slack_answer_cycle(messaging_resolver=lambda _o: backend, reader=reader)

        row.refresh_from_db()
        assert (Task.objects.count(), backend.replies, row.loop_replied_at is not None) == (0, [], True)
        reader.assert_not_called()

    def test_a_binding_that_cannot_be_read_never_reaches_the_coordinator_and_is_retried(self) -> None:
        backend = RecordingBackend(user_id=OWNER_SLACK_ID)
        row = PendingChatInjection.record(
            channel="D1",
            slack_ts="100.0",
            text="hello",
            overlay="",
            context=DmContext(user_id=OWNER_SLACK_ID, thread_ts=ROOT),
        )
        assert row is not None

        with patch("teatree.loop.slack_answer.cycle.ThreadBinding") as binding:
            binding.objects.filter.side_effect = RuntimeError("database unavailable")
            report = run_slack_answer_cycle(messaging_resolver=lambda _o: backend)

        row.refresh_from_db()
        assert (Task.objects.count(), report.errors, row.loop_replied_at) == (0, 1, None)
