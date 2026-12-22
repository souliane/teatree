"""An addressee's reply in a waiting card's thread whose first binding was skipped is bound again."""

import dataclasses
import datetime as dt
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DmContext, PendingChatInjection, Ticket, TicketDmPost, TicketDmThread
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.loop import tick_budget
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import bind_reply
from teatree.loop.reply_replay import REPLAYED_AUDIT_ACTION, replay_card_replies
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_CARD, OWNER_SLACK_ID

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_overlay() -> Iterator[None]:
    with patch("teatree.core.overlay_loader.get_all_overlays", return_value={}):
        yield


_CHANNEL = "D-owner"
_CARD = dataclasses.replace(
    OWNER_CARD,
    options=(
        CardOption("Remove them", "I delete the rows.", recommended=True),
        CardOption("Keep them", "I leave them."),
    ),
)


@dataclass
class FakeMessaging:
    thread_members: list[str] = field(default_factory=list)
    updates: list[str] = field(default_factory=list)
    user_id: str = OWNER_SLACK_ID

    def open_dm(self, user_id: str) -> str:
        return _CHANNEL if user_id == self.user_id else "D-other"

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return [{"ts": ts} for ts in self.thread_members]

    def update_message(self, *, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        _ = (channel, text, blocks)
        self.updates.append(ts)
        return {"ok": True}


def _statement(text: str) -> InboundReading:
    _ = text
    return InboundReading(
        intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
    )


def _card(text: str, *, slack_ts: str) -> DeferredQuestion:
    return DeferredQuestion.record(text, slack_channel=_CHANNEL, slack_ts=slack_ts, card=_CARD, composed=True)


def _skipped_reply(
    text: str, *, slack_ts: str, thread_ts: str, user_id: str = OWNER_SLACK_ID, age: dt.timedelta = dt.timedelta(0)
) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=_CHANNEL, slack_ts=slack_ts, text=text, context=DmContext(user_id=user_id, thread_ts=thread_ts)
    )
    assert row is not None
    PendingChatInjection.objects.filter(pk=row.pk).update(
        loop_replied_at=timezone.now(),
        answer_kind=PendingChatInjection.AnswerKind.SESSION,
        received_at=timezone.now() - age,
    )
    return row


def _replay(backend: FakeMessaging | None = None) -> int:
    messaging = backend or FakeMessaging()
    return replay_card_replies(messaging_resolver=lambda _overlay: messaging, reader=_statement)


class TestASkippedReplyIsBoundOnReplay:
    def test_the_addressees_choice_in_the_card_thread_answers_the_card(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")

        assert _replay() == 1

        card.refresh_from_db()
        assert card.answer_text == "Remove them"
        assert card.resolved_via == DeferredQuestion.ResolvedVia.SLACK
        assert DeferredQuestionAudit.objects.get(question=card, action="answered").resolver_id == (
            f"slack:{OWNER_SLACK_ID}"
        )

    def test_a_reply_under_the_cards_ticket_root_answers_the_card(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.test/issues/1")
        thread = TicketDmThread.objects.create(ticket=ticket, channel=_CHANNEL, root_ts="50.0", generation=1)
        card = _card("Remove the stale rows?", slack_ts="100.0")
        TicketDmPost.objects.create(thread=thread, generation=1, channel=_CHANNEL, slack_ts="100.0", question=card)
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="50.0")

        assert _replay() == 1

        card.refresh_from_db()
        assert card.answer_text == "Remove them"

    def test_the_answered_card_is_closed_in_place(self) -> None:
        _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")
        backend = FakeMessaging()

        _replay(backend)

        assert backend.updates == ["100.0"]


class TestWhatReplayNeverBinds:
    def test_a_generic_acknowledgment_binds_nothing(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("ok thanks", slack_ts="200.0", thread_ts="100.0")

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending

    def test_a_reply_from_someone_other_than_the_addressee_binds_nothing(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0", user_id="U-colleague")

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending

    def test_a_thread_holding_two_waiting_cards_binds_nothing(self) -> None:
        first = _card("Remove the stale rows?", slack_ts="100.0")
        second = _card("Remove the stale branches?", slack_ts="150.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")

        assert _replay(FakeMessaging(thread_members=["150.0"])) == 0

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.is_pending
        assert second.is_pending

    def test_an_action_card_binds_nothing(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        DeferredQuestion.objects.filter(pk=card.pk).update(
            evidence={"action": {"kind": "void", "target": "task:1", "binding": "b1"}}
        )
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending

    def test_a_reply_older_than_a_day_is_not_replayed(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0", age=dt.timedelta(hours=25))

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending

    def test_a_reply_written_before_the_card_is_not_replayed(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="300.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="300.0")

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending

    def test_a_reply_the_live_cycle_has_not_seen_is_left_to_it(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        row = _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")
        PendingChatInjection.objects.filter(pk=row.pk).update(loop_replied_at=None)

        assert _replay() == 0

        card.refresh_from_db()
        assert card.is_pending


class TestEachReplyIsReadOncePerCard:
    def test_a_reply_that_bound_nothing_is_not_read_again(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("ok thanks", slack_ts="200.0", thread_ts="100.0")
        backend = FakeMessaging()

        with patch("teatree.loop.reply_replay.bind_reply", wraps=bind_reply) as binder:
            _replay(backend)
            _replay(backend)

        card.refresh_from_db()
        assert card.is_pending
        assert binder.call_count == 1
        assert (
            DeferredQuestionAudit.objects.filter(question=card, action=REPLAYED_AUDIT_ACTION, note="200.0").count() == 1
        )

    def test_a_reply_whose_replay_failed_is_tried_again(self) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")
        backend = FakeMessaging()

        def unavailable(_overlay: str) -> FakeMessaging:
            msg = "no reading"
            raise RuntimeError(msg)

        assert replay_card_replies(messaging_resolver=unavailable, reader=_statement) == 0
        assert not DeferredQuestionAudit.objects.filter(question=card, action=REPLAYED_AUDIT_ACTION).exists()
        assert replay_card_replies(messaging_resolver=lambda _overlay: backend, reader=_statement) == 1


class TestAReplayOutOfTickBudget:
    def test_a_pass_with_no_budget_left_reads_no_thread_and_leaves_the_reply_for_the_next_pass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        card = _card("Remove the stale rows?", slack_ts="100.0")
        _skipped_reply("Remove them", slack_ts="200.0", thread_ts="100.0")
        monkeypatch.setenv(tick_budget.TICK_BUDGET_ENV, f"{time.time() - 1:.3f}")

        with tick_budget.bounded_pass(45.0):
            assert _replay() == 0

        monkeypatch.delenv(tick_budget.TICK_BUDGET_ENV)
        assert _replay() == 1
        card.refresh_from_db()
        assert card.answer_text == "Remove them"
