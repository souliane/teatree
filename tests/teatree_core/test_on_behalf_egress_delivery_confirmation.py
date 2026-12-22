"""A colleague post that did not LAND must not spend its approval or retire a question.

Two halves of one contract — the gate consumes a single-use ``OnBehalfApproval``
and writes an ``OnBehalfAudit`` around ``publish``, and ``deliver_user_dm``'s
threaded self-DM answer retires the queued question it replies to. Both ran on
the mere RETURN of the wire call, so a Slack ``{"ok": false, "error":
"missing_scope"}`` burned the approval / recorded an audit for a post nobody saw,
and stamped a question answered by a DM Slack refused.
"""

from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting, OnBehalfApproval, OutboundClaim, PendingChatInjection
from teatree.core.models.on_behalf_approval import OnBehalfAudit, canonical_on_behalf_target
from teatree.core.models.send_audit import SendAudit
from teatree.core.on_behalf_egress import (
    NO_TOKEN_FOR_DESTINATION,
    EgressAttempt,
    OnBehalfSlackEgress,
    observe_on_behalf_egress,
)
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict
from tests._control_store import ControlStore
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture

_DM_CHANNEL = "D_SELF"
_USER_ID = "U_OPERATOR"
_COLLEAGUE = "C_REVIEW"
_TARGET = "https://github.com/o/r/pull/1"
_CANON = canonical_on_behalf_target(_TARGET)
_APPROVER = "U-OPERATOR"
_QUESTION_TS = "1780757000.000100"


@pytest.fixture(autouse=True)
def _allow_expected_colleague_channel() -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{_COLLEAGUE}"])


@dataclass
class _Fake:
    """Messaging backend whose wire calls and DM delivery are separately scripted."""

    routed_response: RawAPIDict = field(default_factory=lambda: {"ok": True})
    dm_response: RawAPIDict = field(default_factory=lambda: {"ok": True, "ts": "1700000000.0001"})

    def _is_self_dm(self, channel: str) -> bool:
        return bool(channel) and channel in {_DM_CHANNEL, _USER_ID}

    def route_token(self, channel: str) -> str:
        return "xoxb-bot" if self._is_self_dm(channel) else "xoxp-user"

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        return dict(self.routed_response)

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        return dict(self.routed_response)

    def open_dm(self, user_id: str) -> str:
        return _DM_CHANNEL

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        return dict(self.dm_response)

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return "https://slack.example/p1"


class TestApprovalSurvivesAnUnlandedColleaguePost(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        control_store.set_setting("overlays", {"acme": {"slack_user_id": _USER_ID}})
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _Fake())

    def test_ok_false_react_leaves_the_approval_unconsumed_and_unaudited(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="merge_reaction", approver_id=_APPROVER)
        fake = _Fake(routed_response={"ok": False, "error": "missing_scope"})

        response = OnBehalfSlackEgress(fake).react(
            channel=_COLLEAGUE,
            ts="1.1",
            emoji="merge",
            target=_TARGET,
            action="merge_reaction",
        )

        assert response == {"ok": False, "error": "missing_scope"}
        refusal = OutboundClaim.objects.get(idempotency_key=OutboundClaim.reaction_key(_COLLEAGUE, "1.1", "merge"))
        assert refusal.drift_reason == "refused: missing_scope"
        assert refusal.target_url == _TARGET
        assert OnBehalfApproval.objects.get(target=_CANON, action="merge_reaction").consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_a_recorded_reaction_refusal_does_not_send_or_audit_again(self) -> None:
        action = "merge_reaction"
        OnBehalfApproval.record(target=_TARGET, action=action, approver_id=_APPROVER)
        fake = _Fake(routed_response={"ok": False, "error": "is_archived"})
        with patch.object(fake, "react_routed", wraps=fake.react_routed) as wire:
            for _ in range(2):
                result = OnBehalfSlackEgress(fake).react(
                    channel=_COLLEAGUE, ts="1.1", emoji="merge", target=_TARGET, action=action
                )
                assert result["error"] == "is_archived"
            assert wire.call_count == 1
        assert list(SendAudit.objects.filter(action=action).values_list("allowlist_verdict", flat=True)) == [
            SendAudit.Verdict.REFUSED
        ]
        assert OnBehalfApproval.objects.get(target=_CANON, action=action).consumed_at is None

    def test_empty_body_post_leaves_the_approval_unconsumed(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="review_nag_post", approver_id=_APPROVER)
        fake = _Fake(routed_response={})

        response = OnBehalfSlackEgress(fake).post(
            channel=_COLLEAGUE,
            text="nag",
            target=_TARGET,
            action="review_nag_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert response == NO_TOKEN_FOR_DESTINATION
        assert OnBehalfApproval.objects.get(target=_CANON, action="review_nag_post").consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_already_reacted_places_nothing_so_spends_no_approval_and_audits_nothing(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="merge_reaction", approver_id=_APPROVER)
        fake = _Fake(routed_response={"ok": False, "error": "already_reacted"})

        attempts: list[EgressAttempt] = []
        with observe_on_behalf_egress(attempts.append):
            response = OnBehalfSlackEgress(fake).react(
                channel=_COLLEAGUE,
                ts="1.1",
                emoji="merge",
                target=_TARGET,
                action="merge_reaction",
            )

        assert [(a.outcome.value, a.reason) for a in attempts] == [("unchanged", "already_reacted")]

        assert response == {"ok": False, "error": "already_reacted"}
        assert OnBehalfApproval.objects.get(target=_CANON, action="merge_reaction").consumed_at is None
        assert not OnBehalfAudit.objects.exists()

    def test_successful_post_still_consumes_and_audits(self) -> None:
        OnBehalfApproval.record(target=_TARGET, action="review_nag_post", approver_id=_APPROVER)

        OnBehalfSlackEgress(_Fake()).post(
            channel=_COLLEAGUE,
            text="nag",
            target=_TARGET,
            action="review_nag_post",
            context=OnBehalfContext(own_mr=True, target=_TARGET),
        )

        assert OnBehalfApproval.objects.get(target=_CANON, action="review_nag_post").consumed_at is not None
        assert OnBehalfAudit.objects.count() == 1


class TestQuestionRetiresOnlyOnAnAcceptedAnswer(TestCase):
    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        control_store.set_setting("overlays", {"acme": {"slack_user_id": _USER_ID}})
        seed_forbidding_posture()
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: _Fake())

    def _record_question(self) -> None:
        PendingChatInjection.record(channel=_DM_CHANNEL, slack_ts=_QUESTION_TS, text="why was it cancelled?")

    def test_refused_dm_leaves_the_question_pending(self) -> None:
        self._record_question()
        fake = _Fake(dm_response={"ok": False, "error": "missing_scope"})

        OnBehalfSlackEgress(fake).post(
            channel=_DM_CHANNEL,
            text="it raced the migration",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts=_QUESTION_TS,
        )

        row = PendingChatInjection.objects.get()
        assert row.answered_at is None
        assert row.loop_replied_at is None

    def test_accepted_dm_without_a_timestamp_leaves_the_question_pending(self) -> None:
        self._record_question()
        fake = _Fake(dm_response={"ok": True})

        OnBehalfSlackEgress(fake).post(
            channel=_DM_CHANNEL,
            text="answer",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts=_QUESTION_TS,
        )

        assert PendingChatInjection.objects.get().answered_at is None

    def test_delivered_answer_still_retires_the_question(self) -> None:
        self._record_question()

        OnBehalfSlackEgress(_Fake()).post(
            channel=_DM_CHANNEL,
            text="answer",
            target=_DM_CHANNEL,
            action="cli_notify_post",
            thread_ts=_QUESTION_TS,
        )

        assert PendingChatInjection.objects.get().answered_at is not None
