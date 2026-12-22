"""Admin cards of one topic share one Slack thread: the first card opens it, the rest reply in it."""

import ast
import itertools
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase

import teatree
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.models import (
    DeferredQuestion,
    DmContext,
    OperatorIdentity,
    PendingChatInjection,
    Session,
    Task,
    Ticket,
)
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from teatree.core.owner_dm import card_topics
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import BoundAnswer, CardThreadStop, UnmatchedCardThread, bind_reply
from teatree.types import AdminCardKind
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD, admin_channel_set

ISSUE_URL = "https://github.com/acme/app/issues/70"


def _backend() -> MagicMock:
    stamps = (f"1700000000.{n:06d}" for n in itertools.count(1))
    posted: list[tuple[str, str]] = []

    def post(**kwargs: str) -> dict[str, object]:
        ts = next(stamps)
        posted.append((ts, kwargs.get("thread_ts") or ts))
        return {"ok": True, "ts": ts}

    backend = MagicMock()
    backend.user_id = "U_ME"
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.side_effect = post
    backend.fetch_thread_replies.side_effect = lambda *, channel, thread_ts: [
        {"ts": ts} for ts, root in posted if root == thread_ts
    ]
    backend.get_permalink.return_value = "https://slack.example/archives/C/p1"
    return backend


def _card(marker: str, about: CardSubject | None = None) -> DeferredQuestion:
    card = OWNER_CARD if about is None else replace(OWNER_CARD, about=about)
    return DeferredQuestion.record("Apply these lessons?", card=card, composed=True, dedupe_marker=marker)


def _threads(backend: MagicMock) -> list[tuple[str, str]]:
    return [(call.kwargs["channel"], call.kwargs["thread_ts"]) for call in backend.post_message.call_args_list]


def _reading(text: str) -> InboundReading:
    _ = text
    return InboundReading(
        intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
    )


class TestOneThreadPerTopic(TestCase):
    def setUp(self) -> None:
        self.channel = self.enterContext(admin_channel_set())
        self.backend = _backend()
        self.enterContext(patch.object(card_topics, "configured_slack_owner_ids", return_value={"": "U-OP"}))
        operator = get_user_model().objects.create_superuser(username="alice", email="", password="unused")
        OperatorIdentity.objects.create(user=operator, platform="slack", handle="U-OP")

    def _drain(self) -> None:
        drain_unmirrored_deferred_questions(user_id="U_ME", backend=self.backend)

    def test_two_cards_of_one_subject_share_one_thread(self) -> None:
        first = _card(f"{AdminCardKind.DREAM_LESSON}1")
        self._drain()
        second = _card(f"{AdminCardKind.DREAM_LESSON}2")
        self._drain()

        first.refresh_from_db()
        second.refresh_from_db()
        assert _threads(self.backend) == [(ADMIN_CHANNEL, ""), (ADMIN_CHANNEL, first.slack_ts)]
        assert second.slack_ts != first.slack_ts
        assert first.thread_ts == second.thread_ts == first.slack_ts

    def test_a_card_with_a_ticket_joins_the_tickets_thread_whatever_its_subject(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url=ISSUE_URL)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        parked = DeferredQuestion.record("Which route?", parked_task=task, card=OWNER_CARD, composed=True)
        self._drain()
        linked = _card(f"{AdminCardKind.MERGE_ASK}1", about=CardSubject.issue(ISSUE_URL, "Price rounding"))
        self._drain()

        parked.refresh_from_db()
        linked.refresh_from_db()
        assert parked.topic_key == linked.topic_key == f"ticket:{ticket.pk}"
        assert _threads(self.backend) == [(ADMIN_CHANNEL, ""), (ADMIN_CHANNEL, parked.slack_ts)]

    def _request(self, channel: str) -> Task:
        ticket = Ticket.objects.create(overlay="teatree", issue_url=ISSUE_URL)
        return Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="coordinating",
            slack_origin={"channel": channel, "slack_ts": "1700000000.000500", "asker_level": "admin"},
        )

    def test_a_card_raised_for_a_request_in_its_channel_joins_the_thread_of_that_request(self) -> None:
        task = self._request(ADMIN_CHANNEL)
        first = DeferredQuestion.record("Send this draft?", parked_task=task, card=OWNER_CARD, composed=True)
        self._drain()
        second = _card(f"{AdminCardKind.MERGE_ASK}1", about=CardSubject.issue(ISSUE_URL, "Price rounding"))
        self._drain()

        first.refresh_from_db()
        second.refresh_from_db()
        assert _threads(self.backend) == [(ADMIN_CHANNEL, "1700000000.000500")] * 2
        assert first.thread_ts == second.thread_ts == "1700000000.000500"

    def test_two_cards_the_coordinator_raises_about_different_merge_requests_each_open_their_own_thread(self) -> None:
        conversation = Ticket.objects.create(
            overlay="teatree", issue_url=slack_conversation_anchor(channel=ADMIN_CHANNEL, slack_ts="1.5")
        )
        coordinator = Task.objects.create(
            ticket=conversation,
            session=Session.objects.create(ticket=conversation),
            phase="coordinating",
            slack_origin={"channel": ADMIN_CHANNEL, "slack_ts": "1700000000.000500", "asker_level": "admin"},
        )
        about_a = replace(
            OWNER_CARD,
            about=CardSubject.merge_request("https://gitlab.com/group/project/-/merge_requests/1", "Price rounding"),
        )
        about_b = replace(
            OWNER_CARD,
            about=CardSubject.merge_request(
                "https://gitlab.com/group/project/-/merge_requests/2", "Wait for the answer"
            ),
        )
        first = DeferredQuestion.record("Merge it?", parked_task=coordinator, card=about_a, composed=True)
        self._drain()
        second = DeferredQuestion.record("Merge this one?", parked_task=coordinator, card=about_b, composed=True)
        self._drain()

        first.refresh_from_db()
        second.refresh_from_db()
        assert _threads(self.backend) == [(ADMIN_CHANNEL, ""), (ADMIN_CHANNEL, "")]
        assert first.thread_ts == first.slack_ts
        assert second.thread_ts == second.slack_ts != first.slack_ts

    def test_a_card_for_a_request_made_in_another_channel_opens_its_own_thread(self) -> None:
        DeferredQuestion.record(
            "Send this draft?", parked_task=self._request("D0OWNERDM"), card=OWNER_CARD, composed=True
        )
        self._drain()

        assert _threads(self.backend) == [(ADMIN_CHANNEL, "")]

    def test_a_different_subject_opens_a_thread_of_its_own(self) -> None:
        _card(f"{AdminCardKind.DREAM_LESSON}1")
        other = _card(f"{AdminCardKind.DREAM_LESSON}2", about=CardSubject.factory("The billing export"))
        self._drain()

        other.refresh_from_db()
        assert _threads(self.backend) == [(ADMIN_CHANNEL, ""), (ADMIN_CHANNEL, "")]
        assert other.thread_ts == other.slack_ts

    def test_a_re_ask_stays_in_its_cards_thread(self) -> None:
        first = _card(f"{AdminCardKind.DREAM_LESSON}1")
        self._drain()
        second = _card(f"{AdminCardKind.DREAM_LESSON}2")
        self._drain()
        first.refresh_from_db()
        self.backend.post_message.reset_mock()

        drain_deferred_questions(user_id="U_ME", backend=self.backend)

        assert _threads(self.backend) == [(ADMIN_CHANNEL, first.slack_ts)] * 2
        second.refresh_from_db()
        assert second.thread_ts == first.slack_ts

    def _two_cards_in_one_thread(self) -> tuple[DeferredQuestion, DeferredQuestion]:
        first = _card(f"{AdminCardKind.DREAM_LESSON}1")
        self._drain()
        second = _card(f"{AdminCardKind.DREAM_LESSON}2")
        self._drain()
        first.refresh_from_db()
        second.refresh_from_db()
        return first, second

    def test_a_thread_reply_answers_the_one_card_still_waiting_there(self) -> None:
        first, second = self._two_cards_in_one_thread()
        DeferredQuestion.objects.filter(pk=first.pk).update(answered_at=first.created_at, answer_text="No")

        bound = bind_reply(self._admin_reply("Yes", in_thread=first.slack_ts), reader=_reading, backend=self.backend)

        assert isinstance(bound, BoundAnswer)
        assert (bound.question.pk, bound.answer) == (second.pk, "Yes")

    def test_a_thread_reply_with_two_cards_waiting_answers_neither(self) -> None:
        first, second = self._two_cards_in_one_thread()
        reply = self._admin_reply("Yes", in_thread=first.slack_ts)

        bound = bind_reply(reply, reader=_reading, backend=self.backend, quiet=True)

        assert not isinstance(bound, BoundAnswer)
        assert not card_topics.reply_is_for(first, thread_ts=first.slack_ts, reply_ts=reply.slack_ts)
        assert not card_topics.reply_is_for(second, thread_ts=first.slack_ts, reply_ts=reply.slack_ts)

    def test_a_reply_under_a_withdrawn_card_in_its_thread_still_finds_a_reader(self) -> None:
        card = _card(f"{AdminCardKind.DREAM_LESSON}1")
        self._drain()
        card.refresh_from_db()
        DeferredQuestion.objects.filter(pk=card.pk).update(dismissed_at=card.created_at, dismissed_reason="healed")

        reply = self._admin_reply("why was this dropped?", in_thread=card.slack_ts, user="U_ME")

        bound = bind_reply(reply, reader=_reading, backend=self.backend)

        assert bound == UnmatchedCardThread(CardThreadStop.WITHDRAWN, card.pk)

    def test_a_reply_that_names_no_card_of_a_shared_thread_stops_no_chase(self) -> None:
        first, _second = self._two_cards_in_one_thread()
        self._admin_reply("not yet", in_thread=first.slack_ts)
        self.backend.post_message.reset_mock()

        reask_escalated_questions(user_id="U_ME", backend=self.backend)

        assert _threads(self.backend) == [(ADMIN_CHANNEL, first.slack_ts)] * 2

    def test_a_reply_that_answered_the_later_card_never_stops_the_earlier_cards_chase(self) -> None:
        first, second = self._two_cards_in_one_thread()
        reply = self._admin_reply(f"#{second.pk} Yes", in_thread=first.slack_ts)
        bound = bind_reply(reply, reader=_reading, backend=self.backend)
        assert isinstance(bound, BoundAnswer)
        assert bound.question.pk == second.pk
        second.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        self.backend.post_message.reset_mock()

        reask_escalated_questions(user_id="U_ME", backend=self.backend)

        assert _threads(self.backend) == [(ADMIN_CHANNEL, first.slack_ts)]

    def _admin_reply(self, text: str, *, in_thread: str, user: str = "U-OP") -> PendingChatInjection:
        reply = PendingChatInjection.record(
            channel=ADMIN_CHANNEL,
            slack_ts="1700000099.000000",
            text=text,
            context=DmContext(user_id=user, thread_ts=in_thread),
        )
        assert reply is not None
        return reply

    def test_a_top_level_message_never_binds_a_card_inside_a_topic_thread(self) -> None:
        _card(f"{AdminCardKind.DREAM_LESSON}1")
        self._drain()
        nested = _card(f"{AdminCardKind.DREAM_LESSON}2")
        self._drain()
        DeferredQuestion.objects.exclude(pk=nested.pk).update(answered_at=nested.created_at, answer_text="Yes")

        assert DeferredQuestion.sole_for_reply(channel=ADMIN_CHANNEL, after_ts="1700000099.000000") is None


def test_no_module_threads_under_a_cards_own_message_but_the_topic_home() -> None:
    """A card inside a topic thread has a reply ts; ``card_topics.card_thread`` is the one reader of its thread."""
    src = Path(teatree.__file__).parent
    offenders = [
        f"{path.relative_to(src)}:{node.lineno}"
        for path in src.rglob("*.py")
        if path != src / "core" / "owner_dm" / "card_topics.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.keyword)
        and node.arg == "thread_ts"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "slack_ts"
    ]
    assert offenders == []
