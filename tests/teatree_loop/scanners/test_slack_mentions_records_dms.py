"""A DM drained from the Socket Mode queue is recorded even when its live record failed."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.backends.slack import receiver
from teatree.backends.slack.queue_slice import SlicedQueue
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import ConfigSetting, OperatorIdentity, PendingChatInjection, ReviewAssignment
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.loop.scanners.slack_mentions import SlackMentionsScanner
from teatree.loops import slack_inbound
from teatree.types import RawAPIDict
from tests._declared_repos import declaring, reviewed
from tests._owner_channel import OWNER_CARD, OWNER_SLACK_ID
from tests._slack_reply_kit import FakeMessaging as SlackReplyFake
from tests.teatree_core.models.test_review_daily_cap import Forge, mint, reviewer

_HUMAN_DM_TS = "1700000000.000100"
_HUMAN_DM: RawAPIDict = {
    "type": "message",
    "channel_type": "im",
    "ts": _HUMAN_DM_TS,
    "user": "U_HUMAN",
    "channel": "D1",
    "text": "ping",
}
_BOT_DM: RawAPIDict = {
    "type": "message",
    "channel_type": "im",
    "ts": "1700000000.000200",
    "user": "U_BOT",
    "channel": "D1",
    "text": "bot says hi",
}


@dataclass
class FakeMessaging(SlackReplyFake):
    user_id: str = "U_HUMAN"


_COLLEAGUE_DM: RawAPIDict = {**_HUMAN_DM, "ts": "1700000000.000300", "user": "U_COLLEAGUE", "text": "run my job"}


def _queued_for_demo(queue: Path) -> list[str]:
    return [
        record["event"]["ts"] for record in SlicedQueue(queue.with_name("slack-events.demo.jsonl")).unread_records()
    ]


class TestDrainedDmsAreRecorded(TestCase):
    def setUp(self) -> None:
        self.queue = Path(self.enterContext(TemporaryDirectory())) / "slack-events.jsonl"
        self.enterContext(patch.object(receiver, "default_queue_path", return_value=self.queue))

    def _enqueue(self, *events: RawAPIDict) -> None:
        with self.queue.open("a", encoding="utf-8") as queue:
            queue.writelines(json.dumps({"overlay": "demo", "event": event}) + "\n" for event in events)

    @staticmethod
    def _scan(backend: FakeMessaging | None = None) -> None:
        SlackMentionsScanner(backend=backend or FakeMessaging(), overlay="demo").scan()

    def test_the_owners_dm_naming_a_merge_request_is_a_request_made_by_hand(self) -> None:
        url = "https://github.com/org/app/pull/7"
        self._enqueue({**_HUMAN_DM, "text": f"please review {url}"})

        self._scan()

        assert ReviewAssignment.objects.filter(mr_url=url).exists()

    def test_a_dm_whose_live_record_failed_is_recorded_by_the_next_drain(self) -> None:
        self._enqueue(_HUMAN_DM)
        assert PendingChatInjection.objects.count() == 0

        self._scan()

        row = PendingChatInjection.objects.get()
        assert (row.slack_ts, row.text, row.overlay) == (_HUMAN_DM_TS, "ping", "demo")

        self._enqueue(_HUMAN_DM)
        self._scan()

        assert PendingChatInjection.objects.count() == 1

    def test_live_then_drain_logs_one_ignored_app_reply(self) -> None:
        event = {
            **_HUMAN_DM,
            "ts": "101.2",
            "thread_ts": "101.1",
            "user": OWNER_SLACK_ID,
            "api_app_id": "A_OWNER_SCRIPT",
        }
        self._enqueue(event)
        with (
            patch.object(slack_inbound, "messaging_from_overlay", return_value=FakeMessaging(user_id=OWNER_SLACK_ID)),
            patch.object(slack_inbound, "wake_slack_answer"),
            self.assertLogs("teatree.loop.scanners.slack_dm_recorder", level="INFO") as logs,
        ):
            slack_inbound.record_and_wake_slack_answer("demo", event)
            self._scan(FakeMessaging(user_id=OWNER_SLACK_ID))

        assert PendingChatInjection.objects.count() == 0
        assert sum("101.2" in line and "posted through an app token" in line for line in logs.output) == 1

    def test_live_then_drain_reads_a_pending_card_thread_once(self) -> None:
        card = DeferredQuestion.record("Can I ship?", card=OWNER_CARD, slack_channel="D1", slack_ts="102.2")
        event = {
            **_HUMAN_DM,
            "ts": "102.3",
            "thread_ts": "102.1",
            "user": OWNER_SLACK_ID,
            "api_app_id": "A_OWNER_SCRIPT",
        }

        @dataclass
        class ReadingBackend(FakeMessaging):
            user_id: str = OWNER_SLACK_ID
            reads: list[str] = field(default_factory=list)

            def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
                self.reads.append(thread_ts)
                return [{"ts": thread_ts}, {"ts": card.slack_ts}]

        backend = ReadingBackend()
        self._enqueue(event)
        with (
            patch.object(slack_inbound, "messaging_from_overlay", return_value=backend),
            patch.object(slack_inbound, "wake_slack_answer"),
        ):
            slack_inbound.record_and_wake_slack_answer("demo", event)
            SlackMentionsScanner(backend=backend, overlay="demo").scan()

        assert PendingChatInjection.objects.filter(slack_ts="102.3").count() == 1
        assert backend.reads == ["102.1"]

    def test_the_bots_own_drained_dm_is_not_recorded(self) -> None:
        self._enqueue(_BOT_DM, _HUMAN_DM)

        self._scan()

        assert list(PendingChatInjection.objects.values_list("slack_ts", flat=True)) == [_HUMAN_DM_TS]

    def _drained(self, event: RawAPIDict) -> tuple[list[str], list[str], int]:
        self._enqueue(event)
        signals = SlackMentionsScanner(backend=FakeMessaging(), overlay="demo").scan()
        rows = list(PendingChatInjection.objects.values_list("user_id", flat=True))
        return [signal.kind for signal in signals], rows, ReviewAssignment.objects.count()

    def test_an_admins_drained_dm_is_a_row_a_signal_and_a_review_intent(self) -> None:
        url = "https://github.com/org/app/pull/7"

        signals, rows, intents = self._drained({**_HUMAN_DM, "text": f"please review {url}"})

        assert (signals, rows, intents) == (["slack.dm"], [_HUMAN_DM["user"]], 1)

    def test_a_colleagues_drained_dm_is_a_row_and_never_work_for_the_loop(self) -> None:
        colleague = get_user_model().objects.create_user("colleague", email="", password=None)
        OperatorIdentity.objects.create(user=colleague, platform="slack", handle="U_COLLEAGUE")
        url = "https://github.com/org/app/pull/7"

        signals, rows, intents = self._drained({**_COLLEAGUE_DM, "text": f"please review {url}"})

        assert (signals, rows, intents) == ([], ["U_COLLEAGUE"], 0)

    def test_a_strangers_drained_dm_is_a_row_and_never_work_for_the_loop(self) -> None:
        url = "https://github.com/org/app/pull/7"

        signals, rows, intents = self._drained({**_COLLEAGUE_DM, "user": "U_STRANGER", "text": f"please review {url}"})

        assert (signals, rows, intents) == ([], ["U_STRANGER"], 0)
        assert not self.queue.exists()

    def test_registered_operators_drained_dm_is_recorded_after_live_record_failure(self) -> None:
        operator = get_user_model().objects.create_superuser("operator", email="", password=None)
        OperatorIdentity.objects.create(user=operator, platform="slack", handle="U_OPERATOR")
        event = {**_HUMAN_DM, "user": "U_OPERATOR"}
        self._enqueue(event)

        signals = SlackMentionsScanner(backend=FakeMessaging(), overlay="demo").scan()

        assert [signal.payload["ts"] for signal in signals] == [_HUMAN_DM_TS]
        assert PendingChatInjection.objects.get(slack_ts=_HUMAN_DM_TS).user_id == "U_OPERATOR"

    def test_a_failed_card_thread_read_is_retained_while_another_dm_records(self) -> None:
        card = DeferredQuestion.record("Can I ship?", card=OWNER_CARD, slack_channel="D1", slack_ts="100.2")
        failed = {
            **_HUMAN_DM,
            "ts": "100.3",
            "thread_ts": "100.1",
            "user": OWNER_SLACK_ID,
            "api_app_id": "A_OWNER_SCRIPT",
        }
        direct = {**_HUMAN_DM, "ts": "100.4", "user": OWNER_SLACK_ID}
        self._enqueue(failed, direct)

        @dataclass
        class ReadingBackend(FakeMessaging):
            user_id: str = OWNER_SLACK_ID
            read_error: bool = True

            def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
                if self.read_error:
                    message = "Slack read refused"
                    raise RuntimeError(message)
                return [{"ts": thread_ts}, {"ts": card.slack_ts}]

        backend = ReadingBackend()
        scanner = SlackMentionsScanner(backend=backend, overlay="demo")
        first = scanner.scan()

        assert list(PendingChatInjection.objects.values_list("slack_ts", flat=True)) == ["100.4"]
        assert [signal.payload["ts"] for signal in first if signal.kind == "slack.dm"] == ["100.4"]
        assert _queued_for_demo(self.queue) == ["100.3"]

        backend.read_error = False
        retried = scanner.scan()

        assert set(PendingChatInjection.objects.values_list("slack_ts", flat=True)) == {"100.3", "100.4"}
        assert [signal.payload["ts"] for signal in retried if signal.kind == "slack.dm"] == ["100.3"]

    def test_a_batch_whose_recording_raised_stays_queued_and_emits_no_dm_signal(self) -> None:
        self._enqueue(_HUMAN_DM)
        scanner = SlackMentionsScanner(backend=FakeMessaging(), overlay="demo")

        with patch.object(SlackDmRecorder, "record_events", side_effect=RuntimeError("database unavailable")):
            signals = scanner.scan()

        assert [signal for signal in signals if signal.kind == "slack.dm"] == []
        assert _queued_for_demo(self.queue) == [_HUMAN_DM_TS]


_PR_URL = "https://github.com/souliane/teatree/pull/1"


@dataclass
class MentionBacklogMessaging(FakeMessaging):
    mentions: list[RawAPIDict] = field(default_factory=list)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return list(self.mentions)


def _mention(user: str) -> RawAPIDict:
    return {
        "type": "app_mention",
        "ts": "1700000000.000400",
        "channel": "C1",
        "user": user,
        "text": f"please review {_PR_URL}",
    }


class TestMentionsAreAdminOnly(TestCase):
    def setUp(self) -> None:
        self.queue = Path(self.enterContext(TemporaryDirectory())) / "slack-events.jsonl"
        self.enterContext(patch.object(receiver, "default_queue_path", return_value=self.queue))

    def _enqueue(self, event: RawAPIDict) -> None:
        self.queue.write_text(json.dumps({"overlay": "demo", "event": event}) + "\n", encoding="utf-8")

    @staticmethod
    def _scan(backend: FakeMessaging) -> list[str]:
        return [signal.kind for signal in SlackMentionsScanner(backend=backend, overlay="demo").scan()]

    def test_a_queued_owner_mention_is_surfaced_and_recorded_as_a_review_intent(self) -> None:
        self._enqueue(_mention("U_HUMAN"))

        kinds = self._scan(FakeMessaging())

        assert kinds == ["slack.mention"]
        assert ReviewAssignment.objects.get().mr_url == _PR_URL

    def test_an_app_post_under_the_owners_id_leaves_no_hand_request(self) -> None:
        self.enterContext(declaring([reviewed("teatree", "souliane/teatree")]))
        self._enqueue({**_mention("U_HUMAN"), "api_app_id": "A_REVIEW_APP"})

        signals = SlackMentionsScanner(backend=FakeMessaging(), overlay="demo").scan()

        assert not ReviewAssignment.objects.exists()
        assert not any(action.zone == "t3:reviewer" for action in dispatch(signals))

    def test_a_registered_admin_asks_under_their_own_id_with_the_daily_cap_full(self) -> None:
        operator = get_user_model().objects.create_superuser("operator", email="", password=None)
        OperatorIdentity.objects.create(user=operator, platform="slack", handle="U_OPERATOR")
        ConfigSetting.objects.set_value("review_auto_daily_cap", 1)
        self.enterContext(declaring([reviewed("app", "org/app")]))
        host = Forge()
        self.enterContext(patch("teatree.core.review.pr_open_state.get_backend_provider", return_value=host))
        self.enterContext(patch("teatree.core.review.pr_open_state.get_overlay_for_ticket", return_value=object()))
        mint(reviewer(1))
        ticket = reviewer(2)
        scanner = SlackMentionsScanner(backend=FakeMessaging(), overlay=ticket.overlay)
        self.queue.write_text(
            json.dumps(
                {
                    "overlay": ticket.overlay,
                    "event": {**_mention("U_OPERATOR"), "text": f"please review {ticket.issue_url}"},
                }
            )
            + "\n"
        )
        signals = scanner.scan()
        assert [s.kind for s in signals] == ["slack.mention"]
        row = ReviewAssignment.objects.get()
        assert (row.user_id, row.mr_url) == ("U_OPERATOR", ticket.issue_url)
        live = SimpleNamespace(live_head_read=lambda: LiveHeadRead(sha=host.head, unreadable=False))
        with patch("teatree.loop.persistence_reviewer.CodeHostQuery.for_ref", return_value=live):
            persist_agent_actions(dispatch(signals))
        assert ticket.tasks.filter(phase="reviewing").count() == 1

    def test_a_registered_colleague_can_ask_the_bot_under_their_own_id(self) -> None:
        colleague = get_user_model().objects.create_user("colleague")
        OperatorIdentity.objects.create(user=colleague, platform="slack", handle="U_COLLEAGUE")

        class BotMessaging(FakeMessaging):
            def is_own_message(self, message: RawAPIDict) -> bool:
                return message.get("user") == "U_BOT"

        self._enqueue({**_mention("U_COLLEAGUE"), "text": f"<@U_BOT> could you please review <{_PR_URL}>?"})
        signals = SlackMentionsScanner(backend=BotMessaging(), overlay="demo").scan()
        assert signals
        assert ReviewAssignment.objects.get().user_id == "U_COLLEAGUE"

    def test_a_queued_mention_from_a_colleague_is_dropped_with_no_signal_and_no_row(self) -> None:
        self._enqueue(_mention("U_COLLEAGUE"))

        kinds = self._scan(FakeMessaging())

        assert (kinds, ReviewAssignment.objects.count(), self.queue.exists()) == ([], 0, False)

    def test_a_backlog_mention_from_a_colleague_is_dropped_with_no_signal_and_no_row(self) -> None:
        kinds = self._scan(MentionBacklogMessaging(mentions=[_mention("U_COLLEAGUE"), _mention("U_HUMAN")]))

        assert (kinds, ReviewAssignment.objects.count()) == (["slack.mention"], 1)

    def test_a_queued_owner_mention_whose_live_record_failed_is_recorded_once_for_the_answer_cycle(self) -> None:
        self._enqueue({**_mention("U_HUMAN"), "thread_ts": "1700000000.000001"})

        kinds = self._scan(FakeMessaging())
        self._enqueue({**_mention("U_HUMAN"), "thread_ts": "1700000000.000001"})
        self._scan(FakeMessaging())

        row = PendingChatInjection.objects.get()
        assert (kinds, row.channel, row.slack_ts, row.thread_ts, row.user_id) == (
            ["slack.mention"],
            "C1",
            "1700000000.000400",
            "1700000000.000001",
            "U_HUMAN",
        )

    def test_a_queued_mention_from_anyone_but_an_admin_leaves_no_row(self) -> None:
        self._enqueue(_mention("U_COLLEAGUE"))
        self._scan(FakeMessaging())

        assert PendingChatInjection.objects.count() == 0

    def test_an_owner_mention_whose_recording_raised_stays_queued_and_emits_no_signal(self) -> None:
        self._enqueue(_mention("U_HUMAN"))

        with patch.object(SlackDmRecorder, "record_events", side_effect=RuntimeError("database unavailable")):
            kinds = self._scan(FakeMessaging())

        assert kinds == []
        assert _queued_for_demo(self.queue) == ["1700000000.000400"]

    def test_a_blank_owner_id_drops_every_mention(self) -> None:
        self._enqueue(_mention("U_HUMAN"))

        kinds = self._scan(MentionBacklogMessaging(user_id="", mentions=[_mention("U_HUMAN")]))

        assert (kinds, ReviewAssignment.objects.count()) == ([], 0)
