"""OnBehalfSlackEgress — the single colleague-Slack post/react chokepoint.

Symmetric coverage of the gate→route→emit→audit contract:

*   colleague surface under ``ask`` + no approval BLOCKS (raises, never
    reaches the wire);
*   the same with a recorded ``OnBehalfApproval`` FIRES exactly once and
    writes one ``on_behalf_post:`` BotPing (the audit);
*   the self-DM carve-out (the ``route_token`` classifies the user's
    own DM as self) emits ungated/unaudited and consumes no approval;
*   a backend with no ``route_token`` accessor FAILS CLOSED to the gate;
*   the after-receipt DM fires only on a *real* success — never on
    ``already_reacted`` / ``ok:false``.
"""

from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import BotPing, ConfigSetting, OnBehalfApproval, PendingChatInjection, ScannedBroadcast
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.send_proxy import SendBlockedError
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict
from tests._control_store import ControlStore
from tests._slack_reaction_wire import FakeSlackWire
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture

_DM_CHANNEL = "D_SELF"
_USER_ID = "U_OPERATOR"
_COLLEAGUE = "C_REVIEW"
_TARGET = "https://github.com/o/r/pull/1"
_APPROVER = "U-OPERATOR"
_QUESTION_TS = "1780757000.000100"


@pytest.fixture(autouse=True)
def _allow_expected_colleague_channel() -> None:
    # Approval behaviour is exercised against a destination that the send proxy allows.
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{_COLLEAGUE}", "slack:C_UNKNOWN"])


@dataclass
class _RouteAwareFake:
    """Fake MessagingBackend with the ``route_token`` / ``_is_self_dm`` classifier."""

    dm_channel_id: str = _DM_CHANNEL
    user_id: str = _USER_ID
    routed_response: RawAPIDict = field(default_factory=lambda: {"ok": True})
    react_routed_calls: list[tuple[str, str, str]] = field(default_factory=list)
    post_routed_calls: list[tuple[str, str, str]] = field(default_factory=list)
    post_message_calls: list[tuple[str, str, str]] = field(default_factory=list)
    as_bot_flags: list[bool] = field(default_factory=list)

    def _is_self_dm(self, channel: str) -> bool:
        return bool(channel) and channel in {self.dm_channel_id, self.user_id}

    def route_token(self, channel: str) -> str:
        return "xoxb-bot" if self._is_self_dm(channel) else "xoxp-user"

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.react_routed_calls.append((channel, ts, emoji))
        self.as_bot_flags.append(as_bot)
        return dict(self.routed_response)

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.post_routed_calls.append((channel, text, thread_ts))
        self.as_bot_flags.append(as_bot)
        return dict(self.routed_response)

    def open_dm(self, user_id: str) -> str:
        return _DM_CHANNEL

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        self.post_message_calls.append((channel, text, thread_ts))
        return {"ok": True, "ts": "1700000000.0001"}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return "https://slack.example/p1"


@dataclass
class _TokenAwareFake(_RouteAwareFake):
    """Fake whose backend reports whether its routing selected the bot token."""

    selects_bot: bool = False
    asked: list[tuple[str, bool]] = field(default_factory=list)

    def routed_as_bot(self, channel: str, *, as_bot: bool) -> bool:
        self.asked.append((channel, as_bot))
        return as_bot or self.selects_bot


@dataclass
class _NoRouteFake:
    """Fake with NO ``route_token`` accessor — every surface is unclassifiable."""

    react_routed_calls: list[tuple[str, str, str]] = field(default_factory=list)
    post_routed_calls: list[tuple[str, str, str]] = field(default_factory=list)

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        self.react_routed_calls.append((channel, ts, emoji))
        return {"ok": True}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        self.post_routed_calls.append((channel, text, thread_ts))
        return {"ok": True}

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        return {"ok": True, "ts": "1700000000.0001"}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return "https://slack.example/p1"


def _seed_slack_identity(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"acme": {"slack_user_id": _USER_ID}})


class TestColleagueGate(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())
        self.monkeypatch = monkeypatch

    def test_react_blocks_on_colleague_without_approval(self) -> None:
        fake = _RouteAwareFake()
        egress = OnBehalfSlackEgress(fake)
        with pytest.raises(OnBehalfPostBlockedError):
            egress.react(channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction")
        assert fake.react_routed_calls == []
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()

    def test_post_blocks_on_colleague_without_approval(self) -> None:
        fake = _RouteAwareFake()
        egress = OnBehalfSlackEgress(fake)
        with pytest.raises(OnBehalfPostBlockedError):
            egress.post(channel=_COLLEAGUE, text="nag", target=_TARGET, action="review_nag_post")
        assert fake.post_routed_calls == []

    def test_react_fires_once_and_audits_with_recorded_approval(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="merge_reaction", approver_id=_APPROVER)
        fake = _RouteAwareFake()
        response = OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE,
            ts="1.1",
            emoji="merge",
            target=_TARGET,
            action="merge_reaction",
        )
        assert response == {"ok": True}
        assert fake.react_routed_calls == [(_COLLEAGUE, "1.1", "merge")]
        ping = BotPing.objects.get(idempotency_key__startswith=f"on_behalf_post:{_TARGET}:merge_reaction")
        assert ping.status == BotPing.Status.SENT

    def test_post_fires_once_and_audits_with_recorded_approval(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="review_nag_post", approver_id=_APPROVER)
        fake = _RouteAwareFake()
        OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="day-1 nag",
            target=_TARGET,
            action="review_nag_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )
        assert fake.post_routed_calls == [(_COLLEAGUE, "day-1 nag", "")]
        assert BotPing.objects.filter(
            idempotency_key__startswith=f"on_behalf_post:{_TARGET}:review_nag_post",
        ).exists()

    def test_receipt_post_does_not_start_another_receipt(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="receipt", approver_id=_APPROVER)
        fake = _RouteAwareFake()
        with patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post") as notify:
            OnBehalfSlackEgress(fake).post(
                channel=_COLLEAGUE,
                text="receipt",
                target=_TARGET,
                action="receipt",
                context=OnBehalfContext(own_mr=True, target=_TARGET),
                receipt=False,
            )
        assert fake.post_routed_calls == [(_COLLEAGUE, "receipt", "")]
        notify.assert_not_called()

    def test_approval_consumed_single_use(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="merge_reaction", approver_id=_APPROVER)
        fake = _RouteAwareFake()
        egress = OnBehalfSlackEgress(fake)
        egress.react(channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction")
        with pytest.raises(OnBehalfPostBlockedError):
            egress.react(channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction")


class TestSelfDmCarveOut(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def test_self_dm_react_emits_ungated_unaudited(self) -> None:
        fake = _RouteAwareFake()
        response = OnBehalfSlackEgress(fake).react(
            channel=_DM_CHANNEL,
            ts="1.1",
            emoji="eyes",
            target=_DM_CHANNEL,
            action="adhoc_slack_react",
        )
        assert response == {"ok": True}
        assert fake.react_routed_calls == [(_DM_CHANNEL, "1.1", "eyes")]
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()

    def test_self_dm_does_not_consume_approval(self) -> None:
        OnBehalfApproval.record(target=_DM_CHANNEL, action="adhoc_slack_react", approver_id=_APPROVER)
        OnBehalfSlackEgress(_RouteAwareFake()).react(
            channel=_USER_ID,
            ts="1.1",
            emoji="eyes",
            target=_DM_CHANNEL,
            action="adhoc_slack_react",
        )
        approval = OnBehalfApproval.objects.get(target=_DM_CHANNEL, action="adhoc_slack_react")
        assert approval.consumed_at is None

    def test_self_dm_post_is_one_ungated_post_message(self) -> None:
        # The self-DM post is a single post_message — ungated and unaudited,
        # consuming no approval and writing no on_behalf_post BotPing. The fake has
        # no audio method, so any attach attempt would raise.
        fake = _RouteAwareFake()
        response = OnBehalfSlackEgress(fake).post(
            channel=_DM_CHANNEL,
            text="hi",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts="1.1",
        )
        assert response == {"ok": True, "ts": "1700000000.0001"}
        assert fake.post_message_calls == [(_DM_CHANNEL, "hi", "1.1")]
        assert fake.post_routed_calls == []
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()


class TestFailClosed(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()

    def test_no_route_token_backend_blocks_under_a_forbidding_posture(self) -> None:
        fake = _NoRouteFake()
        with pytest.raises(SendBlockedError, match="not on the send-proxy allowlist"):
            OnBehalfSlackEgress(fake).react(
                channel=_DM_CHANNEL,
                ts="1.1",
                emoji="eyes",
                target=_DM_CHANNEL,
                action="adhoc_slack_react",
            )
        assert fake.react_routed_calls == []


class TestAuditOnlyOnRealSuccess(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_permitting_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def test_no_audit_when_ok_false(self) -> None:
        fake = _RouteAwareFake(routed_response={"ok": False, "error": "missing_scope"})
        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE,
            ts="1.1",
            emoji="merge",
            target=_TARGET,
            action="merge_reaction",
        )
        assert fake.react_routed_calls == [(_COLLEAGUE, "1.1", "merge")]
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()

    def test_no_audit_when_already_reacted(self) -> None:
        fake = _RouteAwareFake(routed_response={"ok": False, "error": "already_reacted"})
        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE,
            ts="1.1",
            emoji="merge",
            target=_TARGET,
            action="merge_reaction",
        )
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()

    def test_audit_fires_under_a_permitting_posture_on_success(self) -> None:
        fake = _RouteAwareFake()
        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE,
            ts="1.1",
            emoji="merge",
            target=_TARGET,
            action="merge_reaction",
        )
        assert BotPing.objects.filter(
            idempotency_key__startswith=f"on_behalf_post:{_TARGET}:merge_reaction",
        ).exists()


class TestThreadedAnswerRetiresQuestion(TestCase):
    """The deliberate threaded self-DM answer retires its question.

    The ``notify post --thread-ts`` answer route is the only egress that
    deliberately threads a self-DM under a queued question, so the retire
    fires iff the DM is genuinely an answer. Both gates are
    stamped: ``loop_replied_at`` (the cycle stops re-delegating an answerer
    Task) and ``answered_at`` (the Stop-hook gate stops nagging).
    """

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def _record_question(self) -> None:
        PendingChatInjection.record(channel=_DM_CHANNEL, slack_ts=_QUESTION_TS, text="why was it cancelled?")

    def test_threaded_self_dm_answer_stamps_both_gates(self) -> None:
        self._record_question()

        OnBehalfSlackEgress(_RouteAwareFake()).post(
            channel=_DM_CHANNEL,
            text="it raced the migration",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts=_QUESTION_TS,
        )

        row = PendingChatInjection.objects.get()
        assert row.loop_replied_at is not None
        assert row.answered_at is not None
        assert row.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY

    def test_retired_question_drops_out_of_loop_unreplied(self) -> None:
        self._record_question()

        OnBehalfSlackEgress(_RouteAwareFake()).post(
            channel=_DM_CHANNEL,
            text="answer",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts=_QUESTION_TS,
        )

        assert list(PendingChatInjection.loop_unreplied()) == []

    def test_top_level_self_dm_does_not_retire(self) -> None:
        self._record_question()

        OnBehalfSlackEgress(_RouteAwareFake()).post(
            channel=_DM_CHANNEL,
            text="unrelated status",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts="",
        )

        row = PendingChatInjection.objects.get()
        assert row.loop_replied_at is None
        assert row.answered_at is None

    def test_threaded_self_dm_with_unrelated_thread_leaves_question_open(self) -> None:
        self._record_question()

        OnBehalfSlackEgress(_RouteAwareFake()).post(
            channel=_DM_CHANNEL,
            text="answer to a different thread",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts="2222222222.000000",
        )

        row = PendingChatInjection.objects.get()
        assert row.loop_replied_at is None
        assert row.answered_at is None

    def test_retire_failure_is_swallowed_and_dm_still_delivered(self) -> None:
        self._record_question()
        with patch.object(
            PendingChatInjection,
            "retire_answered_in_thread",
            side_effect=RuntimeError("db locked"),
        ):
            response = OnBehalfSlackEgress(_RouteAwareFake()).post(
                channel=_DM_CHANNEL,
                text="answer",
                target=_DM_CHANNEL,
                action="cli_notify_post",
                thread_ts=_QUESTION_TS,
            )

        assert response.get("ok") is True
        assert PendingChatInjection.objects.get().loop_replied_at is None


class TestUnknownSurfaceRouting(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()

    def test_unknown_surface_logs_explicitly_and_fails_closed(self) -> None:
        """Unknown surface (no route_token) logs surface name and fails closed to gate."""
        fake = _NoRouteFake()
        egress = OnBehalfSlackEgress(fake)

        with patch("teatree.core.on_behalf_egress.logger") as mock_logger, pytest.raises(OnBehalfPostBlockedError):
            egress.post(
                channel="C_UNKNOWN",
                text="post to unknown surface",
                target="https://github.com/o/r/pull/1",
                action="test_action",
            )

        mock_logger.warning.assert_called()
        call_args = str(mock_logger.warning.call_args)
        assert "C_UNKNOWN" in call_args or "unclassifiable" in call_args.lower()

    def test_unknown_surface_react_logs_explicitly_and_fails_closed(self) -> None:
        """Unknown surface (no route_token) for react logs surface name and fails closed to gate."""
        fake = _NoRouteFake()
        egress = OnBehalfSlackEgress(fake)

        with patch("teatree.core.on_behalf_egress.logger") as mock_logger, pytest.raises(OnBehalfPostBlockedError):
            egress.react(
                channel="C_UNKNOWN",
                ts="1.1",
                emoji="eyes",
                target="https://github.com/o/r/pull/1",
                action="test_action",
            )

        mock_logger.warning.assert_called()
        call_args = str(mock_logger.warning.call_args)
        assert "C_UNKNOWN" in call_args or "unclassifiable" in call_args.lower()


class TestAnEmptyWireBodyIsNamed(TestCase):
    """A backend that resolved no token answers ``{}``; the egress names it so no caller prints ``unknown_error``."""

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def test_post_reports_no_token_for_destination_and_keeps_the_approval(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="cli_notify_post", approver_id=_APPROVER)
        fake = _RouteAwareFake(routed_response={})
        response = OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="hi",
            target=_TARGET,
            action="cli_notify_post",
        )
        assert response == {"ok": False, "error": "no_token_for_destination"}
        assert OnBehalfApproval.has_unconsumed(_TARGET, "cli_notify_post")
        assert not BotPing.objects.filter(idempotency_key__startswith="on_behalf_post:").exists()


class TestOutsidePresentAllowedColleagueSlackGoesOutAsTheBot(TestCase):
    """An allowed colleague post under a preset without ``*`` uses the bot token; ``present`` keeps today's route."""

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())

    def _pin(self, name: str, allowed: list[str]) -> None:
        from teatree.core.models import Mode, ModeOverride

        Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
        ModeOverride.objects.set_override(name, reason="pinned by the test")

    def test_an_allowed_update_posts_as_the_bot_under_afk(self) -> None:
        self._pin("afk", ["review_request_resume_post"])
        fake = _RouteAwareFake()

        OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="ready again",
            target=_TARGET,
            action="review_request_resume_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert fake.post_routed_calls == [(_COLLEAGUE, "ready again", "")]
        assert fake.as_bot_flags == [True]

    def test_an_allowed_merge_reaction_reacts_as_the_bot_under_afk(self) -> None:
        self._pin("afk", ["merge_reaction"])
        fake = _RouteAwareFake()

        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction"
        )

        assert fake.as_bot_flags == [True]

    def test_an_unlisted_action_is_held_under_afk(self) -> None:
        self._pin("afk", ["merge_reaction"])
        fake = _RouteAwareFake()

        with pytest.raises(OnBehalfPostBlockedError):
            OnBehalfSlackEgress(fake).post(channel=_COLLEAGUE, text="nag", target=_TARGET, action="review_nag_post")
        assert fake.post_routed_calls == []

    def test_present_keeps_the_destination_route(self) -> None:
        self._pin("present", ["*"])
        fake = _RouteAwareFake()

        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction"
        )

        assert fake.as_bot_flags == [False]


class TestTheReceiptNamesWhoActed(TestCase):
    """The after-post receipt names the identity the wire call used: the owner or the factory bot."""

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _RouteAwareFake())
        self.receipts: list[str] = []
        monkeypatch.setattr(
            "teatree.core.owner_dm.receipt_delivery.deliver_receipt",
            lambda *, key, text, artifact_url, message: self.receipts.append(text),
        )

    def _pin(self, name: str, allowed: list[str]) -> None:
        from teatree.core.models import Mode, ModeOverride

        Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
        ModeOverride.objects.set_override(name, reason="pinned by the test")

    def _react(self, fake: _RouteAwareFake) -> None:
        OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction"
        )

    def test_a_reaction_made_by_the_bot_says_the_factory_bot_acted(self) -> None:
        self._pin("afk", ["merge_reaction"])
        fake = _RouteAwareFake()

        self._react(fake)

        assert fake.as_bot_flags == [True]
        assert len(self.receipts) == 1
        assert self.receipts[0].startswith(f"Posted by the factory bot to {_COLLEAGUE}.")
        assert "under your identity" not in self.receipts[0]

    def test_a_reaction_in_the_owner_voice_says_under_your_identity(self) -> None:
        self._pin("present", ["*"])
        fake = _RouteAwareFake()

        self._react(fake)

        assert fake.as_bot_flags == [False]
        assert len(self.receipts) == 1
        assert self.receipts[0].startswith(f"Posted under your identity to {_COLLEAGUE}.")

    def test_a_post_made_by_the_bot_says_the_factory_bot_acted(self) -> None:
        self._pin("afk", ["review_request_resume_post"])
        fake = _RouteAwareFake()

        OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="ready again",
            target=_TARGET,
            action="review_request_resume_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert fake.as_bot_flags == [True]
        assert len(self.receipts) == 1
        assert self.receipts[0].startswith(f"Posted by the factory bot to {_COLLEAGUE}.")

    def test_a_post_the_backend_routed_to_the_bot_token_says_the_factory_bot_acted(self) -> None:
        self._pin("present", ["*"])
        fake = _TokenAwareFake(selects_bot=True)

        OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="ready again",
            target=_TARGET,
            action="review_request_resume_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert fake.as_bot_flags == [False]
        assert fake.asked == [(_COLLEAGUE, False)]
        assert self.receipts[0].startswith(f"Posted by the factory bot to {_COLLEAGUE}.")

    def test_a_post_the_backend_routed_to_the_user_token_says_under_your_identity(self) -> None:
        self._pin("present", ["*"])
        fake = _TokenAwareFake(selects_bot=False)

        OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="ready again",
            target=_TARGET,
            action="review_request_resume_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert fake.asked == [(_COLLEAGUE, False)]
        assert self.receipts[0].startswith(f"Posted under your identity to {_COLLEAGUE}.")

    def test_a_reaction_the_backend_routed_to_the_bot_token_says_the_factory_bot_acted(self) -> None:
        self._pin("present", ["*"])
        fake = _TokenAwareFake(selects_bot=True)

        self._react(fake)

        assert fake.as_bot_flags == [False]
        assert self.receipts[0].startswith(f"Posted by the factory bot to {_COLLEAGUE}.")

    def test_a_bot_route_is_passed_to_the_backend_and_still_says_the_factory_bot_acted(self) -> None:
        self._pin("afk", ["merge_reaction"])
        fake = _TokenAwareFake(selects_bot=False)

        self._react(fake)

        assert fake.asked == [(_COLLEAGUE, True)]
        assert self.receipts[0].startswith(f"Posted by the factory bot to {_COLLEAGUE}.")

    def test_the_wire_call_and_the_receipt_share_one_route_read(self) -> None:
        self._pin("present", ["*"])
        fake = _RouteAwareFake()

        with patch("teatree.core.on_behalf_egress.bot_route", side_effect=[{"as_bot": True}, {}]) as route:
            self._react(fake)

        assert route.call_count == 1
        assert fake.as_bot_flags == [True]
        assert self.receipts[0].startswith("Posted by the factory bot to")


class TestTheFactorysOwnAcknowledgement(TestCase):
    """The bot's own acknowledgement goes out without the gate; in the owner's voice the gate decides it."""

    _ACTION, _TS, _MR = "own_acknowledgement", "1794598001.000100", "https://gitlab.example.com/t/p/-/merge_requests/1"

    def setUp(self) -> None:
        seed_forbidding_posture()
        ScannedBroadcast.objects.create(channel=_COLLEAGUE, slack_ts=self._TS, mr_urls=[self._MR])
        self.enterContext(patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post"))
        self.wire = FakeSlackWire(self._TS)
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))

    def acknowledge(self, *, owner_dm_only: bool) -> RawAPIDict:
        backend = SlackBotBackend(
            bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", owner_dm_only=owner_dm_only
        )
        return OnBehalfSlackEgress(backend).react(
            channel=_COLLEAGUE,
            ts=self._TS,
            emoji="hammer_and_wrench",
            target=self._MR,
            action=self._ACTION,
            own_reaction=True,
        )

    def test_as_the_bot_it_goes_out_with_no_approval(self) -> None:
        assert self.acknowledge(owner_dm_only=False).get("ok")

        assert self.wire.calls == [("reactions.add", "U0FACTORYBOT")]

    def test_as_the_owner_the_gate_holds_it_without_an_approval(self) -> None:
        with pytest.raises(OnBehalfPostBlockedError):
            self.acknowledge(owner_dm_only=True)

        assert self.wire.calls == []

    def test_as_the_owner_it_goes_out_once_the_gate_allows_it(self) -> None:
        OnBehalfApproval.record(self._MR, self._ACTION, _APPROVER)

        assert self.acknowledge(owner_dm_only=True).get("ok")

        assert self.wire.calls == [("reactions.add", "U0ADMIN")]
