"""Tests for :class:`RedCardScanner` — user RED CARD signal detection.

The scanner watches three surfaces:

1. ``:red_circle:`` reactions added by the user to an agent message.
2. ``:no_entry_sign:`` reactions added by the user to an agent message.
3. The literal phrase ``"RED CARD"`` (case-insensitive, optional dash or
    space between the words) in a user DM or thread reply.

Each fresh trigger creates one :class:`RedCardSignal` row (idempotent on
``(overlay, channel, slack_ts)``), posts the ``:eyes:`` acknowledgement on
the user's signal, and emits one ``red_card.signal`` ``ScanSignal`` so the
dispatcher can route it to the coordinator's corrective-action workflow.
"""

import datetime as dt
from dataclasses import dataclass, field

import pytest
from django.utils import timezone

from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.models import PendingChatInjection, RedCardSignal
from teatree.core.models.pending_chat_injection import DmContext
from teatree.loop.scanners.red_card import RedCardScanner
from teatree.types import RawAPIDict

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _owner_voice_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.on_behalf_gate_recorded.owner_voice_permitted", lambda: True)


USER = "U0DEMOUSER1"
OTHER_USER = "UOTHER"
CHANNEL = "C0REVIEWCHAN"
DM_CHANNEL = "D0DEMOTEAM1"
AGENT_TS = "1779180557.000100"
SIGNAL_TS = "1779180000.000100"


@dataclass
class FakeMessaging:
    """In-memory MessagingBackend for RED CARD scanner tests."""

    user_id: str = USER
    reactions: list[RawAPIDict] = field(default_factory=list)
    messages_by_ts: dict[tuple[str, str], RawAPIDict] = field(default_factory=dict)
    react_calls: list[tuple[str, str, str]] = field(default_factory=list)

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_reactions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        events, self.reactions = self.reactions, []
        return events

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        return self.messages_by_ts.get((channel, ts), {})

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = channel, text, thread_ts
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        _ = channel, ts, text
        return {}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return ""

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = channel, ts
        return ""

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.react_calls.append((channel, ts, emoji))
        return {"ok": True}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""


def _reaction_event(
    *,
    user: str = USER,
    name: str = "red_circle",
    channel: str = CHANNEL,
    ts: str = AGENT_TS,
    event_ts: str = SIGNAL_TS,
) -> RawAPIDict:
    return {
        "type": "reaction_added",
        "user": user,
        "reaction": name,
        "item": {"type": "message", "channel": channel, "ts": ts},
        "event_ts": event_ts,
    }


def _record_dm(*, text: str, overlay: str = "teatree", ts: str = SIGNAL_TS) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=DM_CHANNEL, slack_ts=ts, text=text, overlay=overlay, context=DmContext(user_id=USER, thread_ts="")
    )
    assert row is not None
    return row


def _agent_message(text: str = "Sure, I'll do X") -> RawAPIDict:
    return {"text": text, "ts": AGENT_TS, "channel": CHANNEL, "user": "B0BOT"}


class TestOnlyTheOwnersDmCanRaiseARedCard:
    def test_a_colleagues_dm_saying_red_card_raises_nothing(self) -> None:
        PendingChatInjection.record(
            channel=DM_CHANNEL,
            slack_ts=SIGNAL_TS,
            text="RED CARD",
            overlay="teatree",
            context=DmContext(user_id=OTHER_USER),
        )

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert (signals, RedCardSignal.objects.count()) == ([], 0)


class TestRedCircleReaction:
    def test_a_reaction_is_recorded_when_its_message_context_is_unreadable(self) -> None:
        refusal = MessagingReadRefusedError("conversations.history", CHANNEL, "missing_scope")

        class RefusedMessaging(FakeMessaging):
            def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
                raise refusal

        scanner = RedCardScanner(backend=RefusedMessaging(reactions=[_reaction_event()]), overlay="teatree")

        assert [signal.kind for signal in scanner.scan()] == ["red_card.signal"]
        row = RedCardSignal.objects.get()
        assert (row.offending_message_ts, row.offending_message_text) == (AGENT_TS, "")

    def test_red_circle_creates_row_and_emits_signal(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="red_circle")],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )
        scanner = RedCardScanner(backend=backend, overlay="teatree")

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["red_card.signal"]
        payload = signals[0].payload
        assert payload["signal_kind"] == RedCardSignal.Kind.RED_CIRCLE.value
        assert payload["user_id"] == USER
        assert payload["channel"] == CHANNEL
        assert payload["overlay"] == "teatree"
        assert payload["offending_message_ts"] == AGENT_TS
        rows = list(RedCardSignal.objects.all())
        assert len(rows) == 1
        assert rows[0].signal_kind == RedCardSignal.Kind.RED_CIRCLE
        assert rows[0].offending_message_text == "Sure, I'll do X"

    def test_red_circle_posts_eyes_on_user_signal(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="red_circle")],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )

        RedCardScanner(backend=backend, overlay="teatree").scan()

        # :eyes: lands on the agent message the user red-carded — the user
        # sees the ack on the same message they reacted to.
        assert backend.react_calls == [(CHANNEL, AGENT_TS, "eyes")]
        row = RedCardSignal.objects.get()
        assert row.state == RedCardSignal.State.EYES_ADDED

    def test_other_user_red_circle_is_ignored(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="red_circle", user=OTHER_USER)],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )

        signals = RedCardScanner(backend=backend, overlay="teatree").scan()

        assert signals == []
        assert RedCardSignal.objects.count() == 0

    def test_unrelated_reaction_is_ignored(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="thumbsup")],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )

        signals = RedCardScanner(backend=backend, overlay="teatree").scan()

        assert signals == []
        assert RedCardSignal.objects.count() == 0


class TestNoEntrySignReaction:
    def test_no_entry_sign_creates_row_and_emits_signal(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="no_entry_sign")],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )

        signals = RedCardScanner(backend=backend, overlay="teatree").scan()

        assert [s.kind for s in signals] == ["red_card.signal"]
        row = RedCardSignal.objects.get()
        assert row.signal_kind == RedCardSignal.Kind.NO_ENTRY_SIGN
        assert backend.react_calls == [(CHANNEL, AGENT_TS, "eyes")]


class TestRedCardText:
    def test_a_red_card_dm_fires_from_a_recorded_row(self) -> None:
        _record_dm(text="that was a red card move")
        backend = FakeMessaging()
        scanner = RedCardScanner(backend=backend, overlay="teatree")

        first = scanner.scan()
        second = scanner.scan()

        assert [s.kind for s in first] == ["red_card.signal"]
        assert first[0].payload["signal_kind"] == RedCardSignal.Kind.RED_CARD_TEXT.value
        assert backend.react_calls == [(DM_CHANNEL, SIGNAL_TS, "eyes")]
        assert second == []

    def test_literal_red_card_in_dm_creates_text_signal(self) -> None:
        _record_dm(text="RED CARD — that was wrong")
        scanner = RedCardScanner(backend=FakeMessaging(), overlay="teatree")

        signals = scanner.scan()

        assert [s.kind for s in signals] == ["red_card.signal"]
        row = RedCardSignal.objects.get()
        assert row.signal_kind == RedCardSignal.Kind.RED_CARD_TEXT
        assert row.signal_text == "RED CARD — that was wrong"
        assert row.channel == DM_CHANNEL

    def test_case_insensitive_match(self) -> None:
        _record_dm(text="this is a red card situation")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert len(signals) == 1
        assert RedCardSignal.objects.count() == 1

    def test_red_dash_card_matches(self) -> None:
        _record_dm(text="red-card!")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert len(signals) == 1

    def test_redcard_one_word_does_not_match(self) -> None:
        _record_dm(text="redcard")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert signals == []
        assert RedCardSignal.objects.count() == 0

    def test_word_red_alone_does_not_match(self) -> None:
        _record_dm(text="the button is red")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert signals == []
        assert RedCardSignal.objects.count() == 0

    def test_text_signal_posts_eyes_on_user_message(self) -> None:
        _record_dm(text="RED CARD")
        backend = FakeMessaging()

        RedCardScanner(backend=backend, overlay="teatree").scan()

        assert backend.react_calls == [(DM_CHANNEL, SIGNAL_TS, "eyes")]


class TestRecordedDmScope:
    def test_another_overlays_recorded_row_does_not_fire(self) -> None:
        _record_dm(text="RED CARD", overlay="other", ts="1779180559.000001")
        _record_dm(text="RED CARD", overlay="teatree", ts="1779180559.000002")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert [s.payload["ts"] for s in signals] == ["1779180559.000002"]

    def test_a_row_recorded_over_24_hours_ago_does_not_fire(self) -> None:
        stale = _record_dm(text="RED CARD", ts="1779180559.000001")
        PendingChatInjection.objects.filter(pk=stale.pk).update(received_at=timezone.now() - dt.timedelta(hours=25))
        _record_dm(text="RED CARD", ts="1779180559.000002")

        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()

        assert [s.payload["ts"] for s in signals] == ["1779180559.000002"]


class TestIdempotency:
    def test_same_reaction_seen_twice_yields_one_row_and_one_signal(self) -> None:
        backend = FakeMessaging(
            reactions=[_reaction_event(name="red_circle")],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )
        scanner = RedCardScanner(backend=backend, overlay="teatree")
        scanner.scan()

        # Re-queue the same event.
        backend.reactions = [_reaction_event(name="red_circle")]
        second = scanner.scan()

        assert second == []
        assert RedCardSignal.objects.count() == 1

    def test_same_dm_seen_twice_yields_one_row(self) -> None:
        _record_dm(text="RED CARD")
        scanner = RedCardScanner(backend=FakeMessaging(), overlay="teatree")
        scanner.scan()
        second = scanner.scan()

        assert second == []
        assert RedCardSignal.objects.count() == 1


class TestOverlayScoping:
    def test_default_overlay_is_empty_string(self) -> None:
        _record_dm(text="RED CARD", overlay="")
        RedCardScanner(backend=FakeMessaging()).scan()
        row = RedCardSignal.objects.get()
        assert row.overlay == ""

    def test_different_overlays_with_same_signal_are_distinct(self) -> None:
        _record_dm(text="RED CARD", overlay="ovA")
        _record_dm(text="RED CARD", overlay="ovB")
        RedCardScanner(backend=FakeMessaging(), overlay="ovA").scan()
        RedCardScanner(backend=FakeMessaging(), overlay="ovB").scan()

        assert RedCardSignal.objects.count() == 2


class TestEventShapeEdges:
    """Defensive branches for malformed Slack events."""

    def test_reaction_without_item_is_skipped(self) -> None:
        backend = FakeMessaging(reactions=[{"type": "reaction_added", "user": USER, "reaction": "red_circle"}])
        signals = RedCardScanner(backend=backend, overlay="teatree").scan()
        assert signals == []

    def test_reaction_with_empty_item_is_skipped(self) -> None:
        backend = FakeMessaging(
            reactions=[{"type": "reaction_added", "user": USER, "reaction": "red_circle", "item": {}}]
        )
        signals = RedCardScanner(backend=backend, overlay="teatree").scan()
        assert signals == []

    def test_dm_row_without_ts_is_skipped(self) -> None:
        PendingChatInjection.objects.create(overlay="teatree", channel=DM_CHANNEL, slack_ts="", text="RED CARD")
        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()
        assert signals == []

    def test_dm_row_without_text_is_skipped(self) -> None:
        PendingChatInjection.objects.create(overlay="teatree", channel=DM_CHANNEL, slack_ts=SIGNAL_TS, text="")
        signals = RedCardScanner(backend=FakeMessaging(), overlay="teatree").scan()
        assert signals == []

    def test_backend_without_fetch_reactions_emits_no_reaction_signals(self) -> None:
        """A messaging backend that doesn't expose ``fetch_reactions`` skips the reaction drain.

        Protects the scanner against backends that only support DM /
        mention flows — the reaction surface is best-effort.
        """

        class NoReactBackend:
            user_id = USER

            def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
                _ = channel, ts
                return {}

            def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
                _ = channel, ts, emoji
                return {}

        signals = RedCardScanner(backend=NoReactBackend(), overlay="teatree").scan()
        assert signals == []
        assert RedCardSignal.objects.count() == 0

    def test_reaction_missing_agent_message_falls_back_to_empty_text(self) -> None:
        backend = FakeMessaging(reactions=[_reaction_event(name="red_circle")])
        signals = RedCardScanner(backend=backend, overlay="teatree").scan()

        assert len(signals) == 1
        row = RedCardSignal.objects.get()
        assert row.offending_message_text == ""

    def test_reaction_without_event_ts_falls_back_to_agent_ts(self) -> None:
        """Slack events without ``event_ts`` fall back to the agent message's ``ts``.

        The fallback keeps the row idempotency key well-defined — single
        row, no crash on the missing field.
        """
        event: RawAPIDict = {
            "type": "reaction_added",
            "user": USER,
            "reaction": "red_circle",
            "item": {"type": "message", "channel": CHANNEL, "ts": AGENT_TS},
        }
        backend = FakeMessaging(
            reactions=[event],
            messages_by_ts={(CHANNEL, AGENT_TS): _agent_message()},
        )

        signals = RedCardScanner(backend=backend, overlay="teatree").scan()

        assert len(signals) == 1
        row = RedCardSignal.objects.get()
        assert row.slack_ts == AGENT_TS

    def test_eyes_post_failure_does_not_raise(self) -> None:
        class _SlackDownError(RuntimeError):
            pass

        class FailingReact(FakeMessaging):
            def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
                _ = channel, ts, emoji
                raise _SlackDownError

        _record_dm(text="RED CARD")

        signals = RedCardScanner(backend=FailingReact(), overlay="teatree").scan()

        # Signal is still emitted; the row is persisted even though the
        # :eyes: post failed (state stays PENDING).
        assert len(signals) == 1
        row = RedCardSignal.objects.get()
        assert row.state == RedCardSignal.State.PENDING


class TestScannerName:
    def test_scanner_name_for_logging(self) -> None:
        backend = FakeMessaging()
        scanner = RedCardScanner(backend=backend, overlay="teatree")
        assert "red_card" in scanner.name


class TestTheAcknowledgementOutsidePresent:
    """While posts in the owner's name are held, :eyes: lands only in the owner's own DM."""

    @pytest.fixture(autouse=True)
    def _held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.on_behalf_gate_recorded.owner_voice_permitted", lambda: False)

    def test_no_ack_in_a_colleague_channel(self) -> None:
        backend = FakeMessaging()
        backend.messages_by_ts[CHANNEL, AGENT_TS] = _agent_message()
        backend.reactions.append(_reaction_event())

        RedCardScanner(backend=backend, overlay="teatree").scan()

        assert backend.react_calls == []
        assert RedCardSignal.objects.count() == 1

    def test_the_ack_still_lands_in_the_owners_own_dm(self) -> None:
        backend = _OwnerDmMessaging()
        _record_dm(text="red card please stop")

        RedCardScanner(backend=backend, overlay="teatree").scan()

        assert backend.react_calls == [(DM_CHANNEL, SIGNAL_TS, "eyes")]


@dataclass
class _OwnerDmMessaging(FakeMessaging):
    def _is_self_dm(self, channel: str) -> bool:
        return channel == DM_CHANNEL
