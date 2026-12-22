import datetime as dt
import itertools
import json
from copy import deepcopy
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import BotPing, DeferredQuestion, ThreadBinding, Ticket, TicketDmPost, TicketDmThread
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_payload import owner_question_payload
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions, reask_escalated_questions
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_question_message import render_blocks, render_text
from teatree.loop.owner_card_composer import compose_pending
from teatree.started_tickets.asks import AskKind, record_ask
from teatree.types import RawAPIDict
from tests._admin_channel_kit import ADMIN_CHANNEL, colleague_routed

BOT_TOKEN = "xoxb-bot"
OWNER = "U0OWNER"
MENTION = f"<@{OWNER}>"
CHANNEL = "D-OWNER"
NOW = dt.datetime(2026, 10, 13, 10, 0, tzinfo=dt.UTC)
FIRST_POST_EPOCH = 1_800_000_000
LANDED_POST_TS = f"{FIRST_POST_EPOCH}.000100"
POST_PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p{FIRST_POST_EPOCH}000000"

CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.PUBLIC_POST,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = CHANNEL
    stamps = itertools.count(FIRST_POST_EPOCH)
    backend.post_message.side_effect = lambda *_args, **_kwargs: {"ok": True, "ts": f"{next(stamps)}.000000"}
    backend.get_permalink.return_value = POST_PERMALINK
    return backend


def _unposted(question: str, *, age: dt.timedelta = dt.timedelta(hours=1)) -> DeferredQuestion:
    row = DeferredQuestion.record(question, card=CARD, composed=True)
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=NOW - age)
    row.refresh_from_db()
    return row


def _posted(question: str, *, age: dt.timedelta, queued_for: dt.timedelta = dt.timedelta(0)) -> DeferredQuestion:
    row = DeferredQuestion.record(
        question, card=CARD, composed=True, slack_channel=ADMIN_CHANNEL, slack_ts=f"{(NOW - age).timestamp():.6f}"
    )
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=NOW - age - queued_for)
    row.refresh_from_db()
    return row


def _only_post(backend: MagicMock) -> RawAPIDict:
    [call] = backend.post_message.call_args_list
    return call.kwargs


class OwnerQuestionChaseTestCase(TestCase):
    def setUp(self) -> None:
        quiet = patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=False)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.backend = _backend()


class TestEveryQuestionPostNamesTheAdmin(OwnerQuestionChaseTestCase):
    def _compose_two_started_ticket_asks(self) -> tuple[Ticket, DeferredQuestion, DeferredQuestion]:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/org/repo/-/issues/1",
            short_description="The started change",
        )
        halt = record_ask(ticket, AskKind.HALT, anchor_pk=0, problem="The review failed", now=timezone.now())
        cancel = record_ask(ticket, AskKind.CANCEL, anchor_pk=0, problem="The run was cancelled", now=timezone.now())
        answer = {
            "decide": "ask",
            "question": "Which handling should we use?",
            "why": "An admin needs to choose how this case is handled.",
        }
        assert compose_pending(one_shot=lambda _facts: json.dumps(answer)).composed == 2
        return ticket, halt, cancel

    def test_each_started_ticket_ask_is_posted_in_the_admin_channel_naming_the_admin(self) -> None:
        _ticket, halt, cancel = self._compose_two_started_ticket_asks()

        posted, _ = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        assert posted == 2
        halt.refresh_from_db()
        cancel.refresh_from_db()
        assert (halt.audience, cancel.audience) == (DeferredQuestion.Audience.ADMIN_QUESTION,) * 2
        assert (halt.slack_channel, cancel.slack_channel) == (ADMIN_CHANNEL, ADMIN_CHANNEL)
        assert [call.kwargs["channel"] for call in self.backend.post_message.call_args_list] == [ADMIN_CHANNEL] * 2
        assert [call.kwargs["text"].startswith(f"{MENTION} ") for call in self.backend.post_message.call_args_list] == [
            True
        ] * 2
        self.backend.open_dm.assert_not_called()

    def test_asks_routed_to_one_colleague_share_their_ticket_thread_in_that_colleagues_chat(self) -> None:
        with colleague_routed() as colleague:
            ticket, halt, cancel = self._compose_two_started_ticket_asks()
            posted, _ = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        assert posted == 2
        halt.refresh_from_db()
        cancel.refresh_from_db()
        thread = TicketDmThread.objects.get(ticket=ticket)
        first, second = self.backend.post_message.call_args_list
        self.backend.open_dm.assert_called_with(colleague)
        assert (halt.slack_channel, cancel.slack_channel) == (CHANNEL, CHANNEL)
        assert thread.root_ts == halt.slack_ts
        assert not first.kwargs["thread_ts"]
        assert second.kwargs["thread_ts"] == thread.root_ts
        assert ThreadBinding.objects.get(channel=CHANNEL, thread_ts=thread.root_ts).ticket_id == ticket.pk
        assert [TicketDmPost.objects.get(question=row).slack_ts for row in (halt, cancel)] == [
            halt.slack_ts,
            cancel.slack_ts,
        ]

    def test_a_first_card_is_posted_in_the_admin_channel_during_quiet_hours(self) -> None:
        row = _unposted("Should I merge the widget change?")

        with patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=True):
            posted, _ = drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        row.refresh_from_db()
        assert (posted, row.slack_channel) == (1, ADMIN_CHANNEL)
        self.backend.open_dm.assert_not_called()

    def test_the_first_post_card_carries_the_mention_in_its_text_and_in_its_first_block(self) -> None:
        row = _unposted("Should I merge the widget change?")

        drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        match _only_post(self.backend):
            case {
                "channel": channel,
                "text": text,
                "blocks": [{"text": {"text": str(first_block)}}, *rest],
                "thread_ts": thread_ts,
            }:
                assert channel == ADMIN_CHANNEL
                assert text == f"{MENTION} {render_text(row)}"
                assert first_block.startswith(f"{MENTION} ")
                assert rest == render_blocks(row)[1:]
                assert not thread_ts
            case unexpected:
                self.fail(f"the first-post card has no mrkdwn section first and a thread_ts: {unexpected}")

    def test_the_bump_into_the_question_thread_carries_the_mention(self) -> None:
        row = _posted("Should I merge the widget change?", age=dt.timedelta(hours=5))

        bumped, _ = reask_escalated_questions(user_id=OWNER, backend=self.backend, now=NOW)

        post = _only_post(self.backend)
        assert bumped == 1
        assert post["thread_ts"] == row.slack_ts
        assert str(post["text"]).startswith(f"{MENTION} Still waiting for your decision")
        assert "blocks" not in post

    def test_a_card_resent_after_a_failed_send_is_tagged_once_and_the_audit_row_stays_untagged(self) -> None:
        _unposted("Should I merge the widget change?")
        self.backend.post_message.side_effect = [
            {"ok": False, "error": "ratelimited"},
            {"ok": True, "ts": LANDED_POST_TS},
        ]

        drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)
        drain_unmirrored_deferred_questions(user_id=OWNER, backend=self.backend)

        failed, resent = [call.kwargs for call in self.backend.post_message.call_args_list]
        assert (failed["channel"], resent["channel"]) == (ADMIN_CHANNEL, ADMIN_CHANNEL)
        assert failed["text"] == resent["text"]
        assert resent["text"].count(MENTION) == 1
        assert str(resent["blocks"]).count(MENTION) == 1
        assert MENTION not in BotPing.objects.get(idempotency_key__startswith="mirror-deferred-question:").text

    def test_text_that_already_names_the_owner_is_not_tagged_again(self) -> None:
        outcome = notify_user_outcome(
            f"{MENTION} the build is red",
            kind=NotifyKind.QUESTION,
            idempotency_key="already-tagged",
            audience=NotifyAudience.ADMIN_QUESTION,
            options=NotifyOptions(backend=self.backend, user_id=OWNER, linkify=False),
        )

        assert outcome.sent
        assert str(_only_post(self.backend)["text"]).count(MENTION) == 1


class TestAColleagueActionPushIsNotTagged(OwnerQuestionChaseTestCase):
    def test_a_delivered_colleague_action_carries_no_mention_in_text_or_blocks(self) -> None:
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "A colleague asked for a review."}}]

        outcome = notify_user_outcome(
            "A colleague asked for a review.",
            kind=NotifyKind.INFO,
            idempotency_key="colleague-action-1",
            audience=NotifyAudience.COLLEAGUE_ACTION,
            options=NotifyOptions(backend=self.backend, user_id=OWNER, blocks=blocks),
        )

        post = _only_post(self.backend)
        assert outcome.sent
        assert "<@" not in str(post["text"])
        assert post["blocks"] == blocks


class TestTheTaggedCardPassesTheRealSlackBackend(TestCase):
    def test_the_voice_gate_lets_the_card_through_under_the_bot_token(self) -> None:
        sent: list[tuple[str, RawAPIDict, str]] = []
        replies: dict[str, RawAPIDict] = {
            "conversations.open": {"ok": True, "channel": {"id": CHANNEL}},
            "chat.postMessage": {"ok": True, "ts": LANDED_POST_TS, "channel": ADMIN_CHANNEL},
        }

        def fake_post(method: str, payload: RawAPIDict, *, token: str = "", **_kwargs: object) -> RawAPIDict:
            sent.append((method, payload, token))
            return replies.get(method, {"ok": True})

        quiet = patch("teatree.core.notify_question_drains.owner_quiet_at", return_value=False)
        quiet.start()
        self.addCleanup(quiet.stop)
        row = _unposted("Should I merge the widget change?")
        backend = SlackBotBackend(bot_token=BOT_TOKEN, user_id=OWNER)

        with patch.object(backend, "_post", fake_post):
            drain_unmirrored_deferred_questions(user_id=OWNER, backend=backend)

        [(_, payload, token)] = [call for call in sent if call[0] == "chat.postMessage"]
        row.refresh_from_db()
        assert token == BOT_TOKEN
        assert payload["channel"] == ADMIN_CHANNEL
        assert str(payload["text"]).startswith(f"{MENTION} ")
        match payload["blocks"]:
            case [{"text": {"text": str(first_block_text)}}, *_]:
                assert first_block_text.startswith(f"{MENTION} ")
            case unexpected:
                self.fail(f"no mrkdwn section first in {unexpected}")
        assert "conversations.open" not in [method for method, _payload, _token in sent]
        assert (row.slack_channel, row.slack_ts) == (ADMIN_CHANNEL, LANDED_POST_TS)


def _section(text: str) -> RawAPIDict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


SECTION = _section("*Pick one*")
TAGGED_SECTION = _section(f"{MENTION} *Pick one*")
MENTION_SECTION = _section(MENTION)


def _tag(text: str, blocks: list[RawAPIDict] | None) -> tuple[str, list[RawAPIDict] | None]:
    return owner_question_payload(text, blocks, OWNER)


class TestTaggingAnOwnerQuestion(TestCase):
    def test_the_text_and_the_first_mrkdwn_section_are_prefixed_and_the_input_is_left_alone(self) -> None:
        blocks: list[RawAPIDict] = [_section("*Pick one*"), {"type": "actions", "elements": []}]
        before = deepcopy(blocks)

        text, tagged = _tag("Pick one.", blocks)

        assert text == f"{MENTION} Pick one."
        assert tagged == [TAGGED_SECTION, blocks[1]]
        assert blocks == before

    def test_no_blocks_stay_no_blocks_and_an_empty_list_stays_empty(self) -> None:
        assert _tag("Pick one.", None) == (f"{MENTION} Pick one.", None)
        assert _tag("Pick one.", []) == (f"{MENTION} Pick one.", [])

    def test_a_first_block_that_is_no_mrkdwn_section_gets_a_mention_section_in_front(self) -> None:
        for first in (
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "ref: question 1"}]},
            {"type": "section"},
            {"type": "section", "text": "raw"},
            {"type": "section", "text": {"type": "plain_text", "text": "Pick one"}},
        ):
            with self.subTest(first=first):
                blocks = [first, SECTION]

                _, tagged = _tag("Pick one.", blocks)

                assert tagged == [MENTION_SECTION, first, SECTION]
                assert blocks == [first, SECTION]

    def test_an_unknown_admin_id_tags_nothing(self) -> None:
        assert owner_question_payload("Pick one.", [SECTION], "") == ("Pick one.", [SECTION])

    def test_a_mention_already_in_the_blocks_is_not_repeated(self) -> None:
        blocks = [MENTION_SECTION, SECTION]

        text, tagged = _tag("Pick one.", blocks)

        assert text == f"{MENTION} Pick one."
        assert tagged == blocks

    def test_a_mention_already_in_the_text_is_not_repeated(self) -> None:
        text, tagged = _tag(f"Heads up {MENTION}, pick one.", [SECTION])

        assert text == f"Heads up {MENTION}, pick one."
        assert tagged == [TAGGED_SECTION]
