"""An owner card reaches Slack: a held reply is not a broken listener, and a card no model can word still goes out."""

import json
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.backends.slack.listener_heartbeat import ListenerBeat
from teatree.core import notify as notify_module
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, PendingChatInjection
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.question_actions import UNROUTED_AUDIT_ACTION
from teatree.loop import owner_card_composer
from teatree.loop.owner_card_composer import MAX_COMPOSE_FAILURES, compose_pending
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from tests._admin_channel_kit import ADMIN_CHANNEL

pytestmark = pytest.mark.django_db

CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.PUBLIC_POST,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)
RECORDED_QUESTION = "Should the factory publish the prepared change?"
CHANNEL = "D_ME"
CARD_TS = "1800000000.000001"
REPLY_TS = "1800000001.000001"


def _shoot() -> dict[str, object]:
    out = StringIO()
    beat = ListenerBeat(updated_at=time.time(), interval_seconds=15, stamps={"test": time.time()})
    with (
        patch("teatree.core.management.commands.checking.read_heartbeat", return_value=beat),
        patch.object(notify_module, "messaging_from_overlay", return_value=MagicMock(user_id="U_ME")),
    ):
        call_command("checking", "shoot", "--json", stdout=out, stderr=StringIO())
    return json.loads(out.getvalue())


def _card_with_a_waiting_reply() -> DeferredQuestion:
    row = DeferredQuestion.record(RECORDED_QUESTION, card=CARD, composed=True, slack_channel=CHANNEL, slack_ts=CARD_TS)
    PendingChatInjection.objects.create(
        channel=CHANNEL,
        slack_ts=REPLY_TS,
        thread_ts=CARD_TS,
        user_id="U_ME",
        text="Yes",
        received_at=timezone.now() - timedelta(minutes=3),
    )
    return row


class TestAHeldReplyIsNotABrokenListener:
    def test_a_reply_nobody_has_answered_yet_still_reads_as_slack_not_processing_answers(self) -> None:
        _card_with_a_waiting_reply()

        report = _shoot()

        assert report["mode"] == "fallback"
        assert "answers" in str(report["reason"])

    def test_a_reply_the_cycle_deliberately_holds_does_not(self) -> None:
        row = _card_with_a_waiting_reply()
        DeferredQuestionAudit.objects.create(
            question=row, action=UNROUTED_AUDIT_ACTION, note=REPLY_TS, resolver_id="card_discussion"
        )

        report = _shoot()

        assert report["mode"] == "slack"
        assert report["reason"] == ""

    def test_a_held_reply_does_not_hide_another_card_whose_reply_is_not_held(self) -> None:
        held = _card_with_a_waiting_reply()
        DeferredQuestionAudit.objects.create(
            question=held, action=UNROUTED_AUDIT_ACTION, note=REPLY_TS, resolver_id="card_discussion"
        )
        other = DeferredQuestion.record(
            "Should the factory keep the parked work?",
            card=CARD,
            composed=True,
            slack_channel=CHANNEL,
            slack_ts="1800000002.000001",
        )
        PendingChatInjection.objects.create(
            channel=CHANNEL,
            slack_ts="1800000003.000001",
            thread_ts=other.slack_ts,
            user_id="U_ME",
            text="No",
            received_at=timezone.now() - timedelta(minutes=3),
        )

        report = _shoot()

        assert report["mode"] == "fallback"

    def test_an_audit_for_a_reply_in_another_channel_does_not_excuse_this_one(self) -> None:
        row = _card_with_a_waiting_reply()
        elsewhere = DeferredQuestion.record(
            "Should the factory close it?",
            card=CARD,
            composed=True,
            slack_channel="D_OTHER",
            slack_ts="1800000009.000001",
        )
        DeferredQuestionAudit.objects.create(
            question=elsewhere, action=UNROUTED_AUDIT_ACTION, note=REPLY_TS, resolver_id="card_discussion"
        )

        report = _shoot()

        assert row.slack_ts == CARD_TS
        assert report["mode"] == "fallback"


def _model_that_times_out(_facts: str, **_kwargs: object) -> str:
    reason = "TimeoutError: timeout"
    raise owner_card_composer.ModelTurnError(reason)


def _post_pass(backend: MagicMock) -> None:
    with patch("teatree.loop.owner_card_composer._model_turn", _model_that_times_out):
        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-USER"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000000"}
    backend.get_permalink.return_value = "https://example.invalid/archives/D-USER/p1700000000000000"
    return backend


class TestACardTheModelCannotWordStillGoesOut:
    def test_it_is_held_while_the_model_lane_may_still_recover(self) -> None:
        row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:1", card=CARD)
        backend = _backend()

        for _ in range(MAX_COMPOSE_FAILURES):
            _post_pass(backend)

        row.refresh_from_db()
        assert row.evidence["composition_failures"] == MAX_COMPOSE_FAILURES
        assert not row.slack_ts
        backend.post_message.assert_not_called()

    def test_after_the_failures_it_goes_out_in_its_recorded_wording_with_its_options(self) -> None:
        row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:1", card=CARD)
        backend = _backend()

        for _ in range(MAX_COMPOSE_FAILURES + 1):
            _post_pass(backend)

        row.refresh_from_db()
        assert row.slack_ts
        assert row.composed_at is not None
        assert row.evidence["composed_question"] == RECORDED_QUESTION
        assert row.evidence["why"] == CARD.why
        assert row.evidence["composition_fallback"] is True
        sent = str(backend.post_message.call_args)
        assert RECORDED_QUESTION in sent
        assert "Yes" in sent
        assert "No" in sent

    def test_a_card_nobody_can_word_because_it_has_no_structured_card_stays_unposted(self) -> None:
        row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:2")
        backend = _backend()

        for _ in range(MAX_COMPOSE_FAILURES + 2):
            _post_pass(backend)

        row.refresh_from_db()
        assert not row.slack_ts
        assert row.composed_at is None
        backend.post_message.assert_not_called()

    def test_a_card_a_model_did_word_is_posted_in_the_models_words_not_the_recorded_ones(self) -> None:
        row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:3", card=CARD)
        backend = _backend()
        answer = json.dumps(
            {
                "decide": "ask",
                "reason": "needs them",
                "question": "Should I send it now?",
                "why": "It changes the plan.",
            }
        )

        with patch("teatree.loop.owner_card_composer._model_turn", lambda _facts, **_kwargs: answer):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        row.refresh_from_db()
        assert row.evidence["composed_question"] == "Should I send it now?"
        assert "composition_fallback" not in row.evidence

    def test_at_night_it_still_goes_out_in_the_admin_channel(self) -> None:
        row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:4", card=CARD)
        backend = _backend()
        with patch("teatree.core.notify_question_drains.night_hold_now", return_value=True):
            for _ in range(MAX_COMPOSE_FAILURES + 1):
                _post_pass(backend)

        row.refresh_from_db()
        assert row.composed_at is not None
        assert (row.slack_channel, row.slack_ts) == (ADMIN_CHANNEL, "1700000000.000000")
        assert backend.post_message.call_args.kwargs["channel"] == ADMIN_CHANNEL
        backend.open_dm.assert_not_called()

    def test_a_pass_with_no_failed_row_leaves_the_composer_report_unchanged(self) -> None:
        DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="blocker:5", card=CARD)

        report = compose_pending(one_shot=lambda _facts: None)

        assert (report.composed, report.dropped, report.failed) == (0, 0, 1)
