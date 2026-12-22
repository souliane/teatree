"""A first card waits at night only while the owner is away from Slack, and the wait is named."""

import dataclasses
import datetime as dt
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core import notify as notify_module
from teatree.core.models import ConfigSetting, DeferredQuestion, PendingChatInjection, Session, Ticket
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.owner_dm.owner_presence import owner_at_slack
from teatree.core.owner_dm.question_delivery_hold import NIGHT_HOLD, delivery_hold
from teatree.loop.owner_card_composer import Failed, settle
from tests._owner_channel import OWNER_CARD, OWNER_DECISION, colleague_routed

_NIGHT = dt.datetime(2026, 10, 12, 3, 0, tzinfo=dt.UTC)
#: The card is routed to a colleague, so its wording names no machinery.
_COLLEAGUE_READABLE = dataclasses.replace(OWNER_CARD, why="The answer decides the next step.")
_OWNER = "U0DEMOOWNER"
_CHANNEL = "D0DEMOOWNER"

pytestmark = pytest.mark.real_quiet_hours


def _at(moment: dt.datetime) -> AbstractContextManager[object]:
    return patch("django.utils.timezone.now", return_value=moment.astimezone(dt.UTC))


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = _CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    return backend


def _card(question: str = "Can I archive the logs?") -> DeferredQuestion:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
    return DeferredQuestion.record(
        question,
        task_session=Session.objects.create(ticket=ticket, agent_id="coding"),
        card=_COLLEAGUE_READABLE,
        composed=True,
    )


def _owner_wrote(sent: dt.datetime, *, received: dt.datetime | None = None, user_id: str = _OWNER) -> None:
    PendingChatInjection.objects.create(
        overlay="acme",
        channel=_CHANNEL,
        slack_ts=f"{sent.timestamp():.6f}",
        user_id=user_id,
        text="are you there?",
        received_at=received or sent,
    )


def _drain(moment: dt.datetime) -> MagicMock:
    backend = _backend()
    with _at(moment), patch.object(notify_module, "messaging_from_overlay", return_value=backend):
        drain_unmirrored_deferred_questions(user_id=_OWNER, backend=backend)
    return backend


class TestTheNightHoldLiftsWhileTheOwnerIsAtSlack(TestCase):
    """An admin card goes to the channel at any hour, so the night hold is shown on a card routed to one colleague."""

    def setUp(self) -> None:
        self.enterContext(colleague_routed())
        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": _OWNER}})

    def test_a_first_card_goes_out_at_night_when_the_owner_wrote_in_slack_ten_minutes_ago(self) -> None:
        row = _card()
        _owner_wrote(_NIGHT - dt.timedelta(minutes=10))

        backend = _drain(_NIGHT)

        backend.post_message.assert_called_once()
        row.refresh_from_db()
        assert row.slack_ts

    def test_the_card_still_waits_at_night(self) -> None:
        cases = {
            "written_too_long_ago": (dt.timedelta(minutes=45), dt.timedelta(minutes=45), _OWNER),
            "old_message_captured_late": (dt.timedelta(hours=3), dt.timedelta(minutes=2), _OWNER),
            "written_by_someone_else": (dt.timedelta(minutes=10), dt.timedelta(minutes=10), "U0SOMEONEELSE"),
        }
        for case, (sent_ago, received_ago, user_id) in cases.items():
            with self.subTest(case):
                PendingChatInjection.objects.all().delete()
                row = _card()
                _owner_wrote(_NIGHT - sent_ago, received=_NIGHT - received_ago, user_id=user_id)

                backend = _drain(_NIGHT)

                backend.post_message.assert_not_called()
                row.refresh_from_db()
                assert row.is_pending
                assert not row.slack_ts

    def test_a_card_the_owner_answered_in_slack_ten_minutes_ago_shows_he_is_there(self) -> None:
        answered = DeferredQuestion.record(
            "Can I ship the widgets?", slack_channel=_CHANNEL, slack_ts="1799990000.000100", **OWNER_DECISION
        )
        with _at(_NIGHT - dt.timedelta(minutes=10)):
            answered.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with _at(_NIGHT):
            assert owner_at_slack() is True
        with _at(_NIGHT + dt.timedelta(minutes=45)):
            assert owner_at_slack() is False


class TestTheWaitIsNamed(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": _OWNER}})

    def test_an_admin_card_goes_out_at_night_and_the_night_hold_still_says_until_when(self) -> None:
        row = _card()

        with _at(_NIGHT):
            assert delivery_hold(row) == ""
        assert NIGHT_HOLD == "held until 08:00 (quiet hours)"

    def test_a_card_whose_wording_failed_says_how_often(self) -> None:
        row = DeferredQuestion.record("Can I archive the logs?", card=OWNER_CARD)

        with _at(_NIGHT):
            assert delivery_hold(row) == ""
            for expected in ("wording failed once", "wording failed 2 times"):
                settle(row, Failed("the model turn failed: TimeoutError: timeout"))
                row.refresh_from_db()
                assert delivery_hold(row) == expected

    def test_a_card_that_is_only_waiting_for_the_next_send_names_no_hold(self) -> None:
        row = _card()

        with _at(_NIGHT.replace(hour=10)):
            assert delivery_hold(row) == ""
        _owner_wrote(_NIGHT - dt.timedelta(minutes=5))
        with _at(_NIGHT):
            assert delivery_hold(row) == ""
