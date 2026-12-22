"""The verified owner's @-mention of the bot in a channel thread is answered in that thread.

A mention of the bot in a channel arrives as an ``app_mention`` event. Only a DM used to become an
answerable ``PendingChatInjection`` row, so the owner's mention woke the answer cycle on an empty queue and
nobody replied. These tests drive the real recorder, the real answer cycle and the real answer delivery; only the
Slack client is a fake.
"""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import OperatorIdentity, PendingChatInjection, Task, ThreadBinding, Ticket
from teatree.core.models.pending_chat_injection import DmContext
from teatree.loop.slack_answer.coordinator_conversation import reaches_coordinator
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loops import slack_inbound
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_SLACK_ID, FakeSlack, work_reading

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

LOG_CHANNEL = "C0LOGS0001"
THREAD_ROOT = "1800000100.000100"
DM_CHANNEL = "D0OWNERDM01"
DM_THREAD_ROOT = "1794298000.000100"
MENTION_TS = "1800000200.000200"
ANSWER = "Two receipts were posted there; nothing else."


def _mention(user: str = OWNER_SLACK_ID, **fields: str) -> RawAPIDict:
    return {
        "type": "app_mention",
        "ts": MENTION_TS,
        "thread_ts": THREAD_ROOT,
        "channel": LOG_CHANNEL,
        "user": user,
        "text": "<@U_BOT_SELF> which parcels left the shop?",
        **fields,
    }


@pytest.fixture
def slack() -> FakeSlack:
    return FakeSlack()


@pytest.fixture(autouse=True)
def listener(slack: FakeSlack) -> object:
    with (
        patch.object(slack_inbound, "messaging_from_overlay", return_value=slack),
        patch.object(slack_inbound, "wake_slack_answer"),
    ):
        yield


def _hear(event: RawAPIDict) -> None:
    slack_inbound.record_and_wake_slack_answer("demo", event)


def _cycle(slack: FakeSlack) -> None:
    run_slack_answer_cycle(messaging_resolver=lambda _overlay: slack, reader=work_reading)


class TestTheOwnersChannelMentionIsAnsweredInItsThread:
    def test_it_becomes_one_row_bound_to_the_channel_and_the_thread(self) -> None:
        _hear(_mention())

        row = PendingChatInjection.objects.get()

        assert (row.channel, row.slack_ts, row.thread_ts, row.user_id) == (
            LOG_CHANNEL,
            MENTION_TS,
            THREAD_ROOT,
            OWNER_SLACK_ID,
        )

    def test_the_row_records_that_it_was_a_mention_of_the_bot(self) -> None:
        _hear(_mention())

        assert PendingChatInjection.objects.get().bot_mention

    def test_a_mention_that_starts_a_thread_has_no_thread_root_and_is_answered_under_itself(self) -> None:
        _hear(_mention(thread_ts=MENTION_TS))

        assert PendingChatInjection.objects.get().thread_ts == ""

    def test_the_coordinator_answers_once_in_the_thread_the_owner_wrote_in(self, slack: FakeSlack) -> None:
        _hear(_mention())

        _cycle(slack)

        task = Task.objects.get()
        assert task.phase == COORDINATING_PHASE
        assert task.slack_answer_context()["channel"] == LOG_CHANNEL
        assert task.slack_answer_context()["slack_ts"] == THREAD_ROOT
        assert slack.replies == []
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=slack):
            record_reactive_envelopes(task, {"answer": {"text": ANSWER, "thread_ref": ""}}, phase=COORDINATING_PHASE)
        assert slack.replies == [(LOG_CHANNEL, THREAD_ROOT, ANSWER)]
        assert [(channel, ts) for channel, ts, _emoji in slack.reactions] == [(LOG_CHANNEL, MENTION_TS)] * 2

    def test_the_same_mention_heard_again_makes_no_second_row_lane_or_reaction(self, slack: FakeSlack) -> None:
        for _ in range(2):
            _hear(_mention())
            _cycle(slack)

        assert (PendingChatInjection.objects.count(), Task.objects.count()) == (1, 1)
        assert len(slack.reactions) == 2

    def test_a_mention_by_a_registered_non_owner_admin_is_one_row_with_bot_mention_and_one_lane(
        self, slack: FakeSlack
    ) -> None:
        admin = get_user_model().objects.create_superuser("operator", email="", password=None)
        OperatorIdentity.objects.create(user=admin, platform="slack", handle="U_OPERATOR")

        _hear(_mention("U_OPERATOR"))
        _cycle(slack)

        row = PendingChatInjection.objects.get()
        assert (row.user_id, row.bot_mention, Task.objects.get().phase) == ("U_OPERATOR", True, COORDINATING_PHASE)

    @pytest.mark.parametrize("sender", ["U_COLLEAGUE", "U_STRANGER"])
    def test_a_mention_by_anyone_but_an_admin_makes_no_row_and_no_lane(self, slack: FakeSlack, sender: str) -> None:
        colleague = get_user_model().objects.create_user("colleague", email="", password=None)
        OperatorIdentity.objects.create(user=colleague, platform="slack", handle="U_COLLEAGUE")

        _hear(_mention(sender))
        _cycle(slack)

        assert (PendingChatInjection.objects.count(), Task.objects.count(), slack.reactions) == (0, 0, [])

    def test_the_bots_own_mention_of_itself_makes_no_row(self) -> None:
        _hear(_mention("U_BOT_SELF"))

        assert PendingChatInjection.objects.count() == 0

    def test_a_mention_posted_through_an_app_token_makes_no_row(self) -> None:
        _hear(_mention(api_app_id="A_OWNER_SCRIPT"))

        assert PendingChatInjection.objects.count() == 0


class TestTheDmPathIsUnchanged:
    def test_the_owners_dm_is_one_row_and_one_coordinator_lane(self, slack: FakeSlack) -> None:
        dm: RawAPIDict = {
            "type": "message",
            "channel_type": "im",
            "ts": "1.0",
            "channel": "D1",
            "user": OWNER_SLACK_ID,
            "text": "yo",
        }

        _hear(dm)
        _hear(dm)
        _cycle(slack)

        row = PendingChatInjection.objects.get()
        assert (row.channel, row.thread_ts) == ("D1", "")
        assert Task.objects.get().phase == COORDINATING_PHASE


def _work_ticket() -> Ticket:
    ticket = Ticket.objects.create(
        overlay="demo", issue_url="https://forge.example/team/repo/-/issues/55", state=Ticket.State.CODED
    )
    ThreadBinding.bind(ticket=ticket, channel=LOG_CHANNEL, thread_ts=THREAD_ROOT)
    ThreadBinding.bind(ticket=ticket, channel=DM_CHANNEL, thread_ts=DM_THREAD_ROOT)
    return ticket


def _plain_dm_reply(ts: str = "1794299500.000200") -> RawAPIDict:
    return {
        "type": "message",
        "channel_type": "im",
        "ts": ts,
        "thread_ts": DM_THREAD_ROOT,
        "channel": DM_CHANNEL,
        "user": OWNER_SLACK_ID,
        "text": "also check the rounding",
    }


def _phases(ticket: Ticket) -> list[str]:
    return list(Task.objects.filter(ticket=ticket).order_by("pk").values_list("phase", flat=True))


class TestTheOwnersMentionInAWorkTicketsThread:
    def test_it_is_answered_by_the_agent_bound_to_that_thread_and_starts_no_coordinator(self, slack: FakeSlack) -> None:
        ticket = _work_ticket()

        _hear(_mention())
        _cycle(slack)

        assert _phases(ticket) == ["answering"]
        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()

    def test_hearing_it_again_makes_no_second_task(self, slack: FakeSlack) -> None:
        _work_ticket()

        for _ in range(2):
            _hear(_mention())
            _cycle(slack)

        assert Task.objects.count() == 1

    def test_a_stop_there_halts_the_task_the_mention_started(self, slack: FakeSlack) -> None:
        ticket = _work_ticket()
        _hear(_mention())
        _cycle(slack)
        [bound] = Task.objects.filter(ticket=ticket)
        Task.objects.filter(pk=bound.pk).update(status=Task.Status.CLAIMED)

        _hear(_mention(ts="1794299400.000400", text="stop"))
        _cycle(slack)

        bound.refresh_from_db()
        assert bound.status == Task.Status.FAILED

    def test_a_colleagues_mention_in_that_thread_makes_no_row_and_no_task(self, slack: FakeSlack) -> None:
        _work_ticket()

        _hear(_mention("U_COLLEAGUE"))
        _cycle(slack)

        assert (PendingChatInjection.objects.count(), Task.objects.count(), slack.reactions) == (0, 0, [])

    def test_the_owners_plain_channel_reply_there_is_recorded_and_goes_to_the_ticket_bound_to_the_thread(
        self, slack: FakeSlack
    ) -> None:
        ticket = _work_ticket()

        _hear({**_mention(), "type": "message", "channel_type": "channel", "text": "and the rounding?"})
        _cycle(slack)

        row = PendingChatInjection.objects.get()
        assert (row.channel, row.thread_ts, row.bot_mention) == (LOG_CHANNEL, THREAD_ROOT, False)
        assert _phases(ticket) == ["answering"]
        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()


class TestAPlainOwnerReplyInAWorkTicketsDmThreadKeepsItsRoute:
    def test_it_is_work_for_the_ticket_not_a_coordinator_turn(self, slack: FakeSlack) -> None:
        ticket = _work_ticket()

        _hear(_plain_dm_reply())
        _cycle(slack)

        assert _phases(ticket) == ["answering"]
        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()

    def test_it_stays_so_after_the_owner_pinged_the_bot_in_another_thread_of_the_ticket(self, slack: FakeSlack) -> None:
        ticket = _work_ticket()
        _hear(_mention())
        _cycle(slack)

        _hear(_plain_dm_reply())
        _cycle(slack)

        assert set(_phases(ticket)) == {"answering"}
        assert not Task.objects.filter(phase=COORDINATING_PHASE).exists()


class TestNoMessageInAWorkThreadReachesTheCoordinator:
    @pytest.mark.parametrize("mention", [False, True], ids=["plain-reply", "mention"])
    def test_the_work_ticket_bound_to_the_thread_keeps_it(self, *, mention: bool) -> None:
        binding = ThreadBinding.objects.get(channel=LOG_CHANNEL, ticket=_work_ticket())
        row = PendingChatInjection.record(
            channel=LOG_CHANNEL,
            slack_ts=MENTION_TS,
            text="<@U_BOT_SELF> and the rounding?" if mention else "and the rounding?",
            overlay="demo",
            context=DmContext(user_id=OWNER_SLACK_ID, thread_ts=THREAD_ROOT, bot_mention=mention),
        )

        assert row is not None
        assert row.bot_mention is mention
        assert not reaches_coordinator(binding)
