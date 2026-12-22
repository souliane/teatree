"""The lifecycle check names an owner card stuck before Slack, or answered there and still open, as internal work."""

import datetime as dt
import json
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConfigSetting, DeferredQuestion, PendingChatInjection
from teatree.loop.owner_card_composer import MAX_COMPOSE_FAILURES, Failed, compose_pending, compose_row, settle
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.detectors.lifecycle_incident import LifecycleIncidentDetector
from tests._owner_channel import ARCHITECTURE_CARD, OWNER_CARD, OWNER_DECISION, a_chat_is_set_up

_OWNER = "U0DEMOOWNER"
_CHANNEL = "D0DEMOOWNER"
_QUIET = "teatree.core.modelkit.reask_cadence.owner_quiet_at"
_TIMEOUT = "the model turn failed: TimeoutError: timeout"


def _reports() -> dict[str, DetectorReport]:
    return {report.payload["kind"]: report for report in LifecycleIncidentDetector().detect()}


def _aged(row: DeferredQuestion, age: dt.timedelta) -> DeferredQuestion:
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - age)
    return row


def _unworded(failures: int) -> DeferredQuestion:
    row = _aged(DeferredQuestion.record("Can I archive the logs?", card=OWNER_CARD), dt.timedelta(minutes=20))
    for _ in range(failures):
        settle(row, Failed(_TIMEOUT))
    return row


def _posted(ts: str = "200.1") -> DeferredQuestion:
    return DeferredQuestion.record("Can I ship the widgets?", slack_channel=_CHANNEL, slack_ts=ts, **OWNER_DECISION)


def _owner_wrote(ago: dt.timedelta, *, user_id: str = _OWNER, thread_ts: str = "", **fields: str) -> None:
    sent = timezone.now() - ago
    PendingChatInjection.objects.create(
        overlay="acme",
        channel=_CHANNEL,
        slack_ts=f"{sent.timestamp():.6f}",
        thread_ts=thread_ts,
        user_id=user_id,
        text="approve",
        received_at=sent,
        **fields,
    )


class _OwnerCardHealth(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": _OWNER}})
        self.enterContext(a_chat_is_set_up())
        self.quiet = self.enterContext(patch(_QUIET, return_value=False))


class TestACardNobodyCouldWord(_OwnerCardHealth):
    def test_a_card_the_composer_gave_up_on_is_internal_work_that_carries_the_stored_error(self) -> None:
        row = _unworded(MAX_COMPOSE_FAILURES)

        for night in (False, True):
            with self.subTest(night=night):
                self.quiet.return_value = night
                reports = _reports()

                report = reports["outbound_unworded"]
                assert report.payload["ids"] == [row.pk]
                assert report.requested_rung == ActionRung.TICKET
                assert "TimeoutError: timeout" in report.payload["suggested_action"]
                assert "outbound_unposted" not in reports

    def test_a_card_whose_wording_is_still_being_retried_stays_with_the_delivery_check(self) -> None:
        _unworded(MAX_COMPOSE_FAILURES - 1)

        reports = _reports()

        assert "outbound_unworded" not in reports
        assert "outbound_unposted" in reports

    def test_a_card_held_for_the_factory_to_check_is_internal_work_not_a_delivery_gap(self) -> None:
        row = _aged(
            DeferredQuestion.record("Can I archive the logs?", card=ARCHITECTURE_CARD), dt.timedelta(minutes=20)
        )
        held = json.dumps({"decide": "ask", "reason": "x", "question": "Q?", "why": "W.", "manual_step": "a handle"})
        settle(row, compose_row(row, one_shot=lambda _facts: held))
        compose_pending(one_shot=lambda _facts: held)

        reports = _reports()

        assert reports["outbound_held"].payload["ids"] == [row.pk]
        assert reports["outbound_held"].requested_rung == ActionRung.TICKET
        assert "a handle" not in reports["outbound_held"].payload["suggested_action"]
        assert "outbound_unposted" not in reports
        assert "outbound_unworded" not in reports


class TestACardHeldBackAtNight(_OwnerCardHealth):
    def setUp(self) -> None:
        super().setUp()
        self.quiet.return_value = True
        _aged(DeferredQuestion.record("Can I archive the logs?", **OWNER_DECISION), dt.timedelta(hours=2))

    def test_it_is_no_gap_while_the_owner_is_away(self) -> None:
        assert "outbound_unposted" not in _reports()

    def test_it_is_a_gap_once_the_owner_has_been_at_slack_for_ten_minutes(self) -> None:
        _owner_wrote(dt.timedelta(minutes=15))

        assert "outbound_unposted" in _reports()

    def test_it_is_no_gap_yet_when_he_only_just_wrote(self) -> None:
        _owner_wrote(dt.timedelta(minutes=2))

        assert "outbound_unposted" not in _reports()


class TestAReplyTheOwnerTypedOnAWaitingCard(_OwnerCardHealth):
    def test_a_reply_nothing_applied_for_half_an_hour_is_internal_work(self) -> None:
        card = _posted()
        _owner_wrote(dt.timedelta(minutes=45), thread_ts=card.slack_ts)

        report = _reports()["outbound_reply_unbound"]

        assert report.payload["ids"] == [card.pk]
        assert report.requested_rung == ActionRung.TICKET

    def test_these_replies_are_not_reported(self) -> None:
        delegated = {"answer_kind": PendingChatInjection.AnswerKind.DELEGATED}
        cases = {
            "typed_a_moment_ago": {"ago": dt.timedelta(minutes=5)},
            "handed_to_the_coordinator": {"ago": dt.timedelta(minutes=45), **delegated},
            "typed_by_someone_else": {"ago": dt.timedelta(minutes=45), "user_id": "U0SOMEONEELSE"},
            "typed_in_another_thread": {"ago": dt.timedelta(minutes=45), "thread_ts": "999.1"},
        }
        for case, fields in cases.items():
            with self.subTest(case):
                DeferredQuestion.objects.all().delete()
                PendingChatInjection.objects.all().delete()
                card = _posted()
                _owner_wrote(**{"thread_ts": card.slack_ts, **fields})

                assert "outbound_reply_unbound" not in _reports()

    def test_a_card_he_answered_is_not_reported(self) -> None:
        card = _posted()
        _owner_wrote(dt.timedelta(minutes=45), thread_ts=card.slack_ts)
        card.apply_answer("Approve", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        assert "outbound_reply_unbound" not in _reports()
