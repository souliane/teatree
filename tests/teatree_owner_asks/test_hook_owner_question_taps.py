import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import DeferredQuestion, DmContext, PendingChatInjection
from teatree.loop.owner_identity import asker_level, is_the_owner
from teatree.loop.question_binding import configured_owner_id, is_question_addressee
from teatree.loop.question_click import answer_from_click
from teatree.owner_asks import question_answers
from teatree.slack_catchup.dm import admin_dm_channels
from teatree.slack_catchup.window import CatchUpRefusedError
from teatree.types import AskerLevel
from tests._h3_hook_kit import OVERLAY_NAME, discovery_failing, without_hook

CONFIGURED = "U0CONFIGURED"
DELIVERED = "U0DELIVERED"
CHANNEL = "D0CARD"
CARD_TS = "1800000000.000100"
TAP_LOGGER = "teatree.owner_asks.question_answers"
CORE_LOGGER = "teatree.loop.question_click"


def backend_of(user_id: str, *, dm: str = CHANNEL) -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, open_dm=lambda _user: dm)


def delivered_to_the_owner() -> object:
    return patch.object(question_answers, "resolve_user_id", return_value=DELIVERED)


class TestOwnerQuestionTapHooks(TestCase):
    def setUp(self) -> None:
        self.enterContext(delivered_to_the_owner())

    def a_card_in_the_delivery_dm(self) -> DeferredQuestion:
        options = [{"label": "Yes", "description": "Go ahead."}]
        return DeferredQuestion.objects.create(
            question="Can I ship?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps(options),
            slack_channel=CHANNEL,
            slack_ts=CARD_TS,
        )

    def tap(self, user: str) -> dict[str, object]:
        return {
            "user": {"id": user},
            "channel": {"id": CHANNEL},
            "message": {"ts": CARD_TS},
            "actions": [
                {"action_id": "owner-question-option-1", "value": "1", "text": {"type": "plain_text", "text": "Yes"}}
            ],
        }

    def unit_of(self, user: str) -> SimpleNamespace:
        return SimpleNamespace(lead=SimpleNamespace(user_id=user), text="hello", rows=[])

    def test_a_backend_without_an_owner_id_takes_the_delivery_id(self) -> None:
        assert configured_owner_id(backend_of("")) == DELIVERED

    def test_without_the_hook_a_backend_without_an_owner_id_has_none(self) -> None:
        with without_hook("owner_identity"):
            assert configured_owner_id(backend_of("")) == ""

    def test_the_delivery_id_is_the_owner_beside_the_configured_one(self) -> None:
        assert [is_the_owner(user, CONFIGURED) for user in (CONFIGURED, DELIVERED, "U0STRANGER")] == [True, True, False]

    def test_without_the_hook_only_the_configured_id_is_the_owner(self) -> None:
        with without_hook("owner_identity"):
            assert [is_the_owner(user, CONFIGURED) for user in (CONFIGURED, DELIVERED)] == [True, False]

    def test_a_catch_up_names_the_delivery_id_when_the_backend_holds_none(self) -> None:
        backend = backend_of("", dm="")

        with pytest.raises(CatchUpRefusedError, match=DELIVERED):
            admin_dm_channels(backend, owner=configured_owner_id(backend), is_admin=None)

    def test_without_the_hook_a_catch_up_finds_no_owner(self) -> None:
        backend = backend_of("", dm="")

        with without_hook("owner_identity"), pytest.raises(CatchUpRefusedError, match="owner ''"):
            admin_dm_channels(backend, owner=configured_owner_id(backend), is_admin=None)

    def test_stored_rows_of_the_delivery_id_count_as_the_owners(self) -> None:
        for number, user in enumerate((CONFIGURED, DELIVERED), 1):
            PendingChatInjection.record(
                channel=CHANNEL,
                slack_ts=f"{number}.0",
                text="hi",
                overlay=OVERLAY_NAME,
                context=DmContext(user_id=user),
            )

        owned = PendingChatInjection.objects.sent_by_owners({OVERLAY_NAME: CONFIGURED})

        assert set(owned.values_list("user_id", flat=True)) == {CONFIGURED, DELIVERED}

    def test_without_the_hook_only_the_configured_id_sent_owner_rows(self) -> None:
        for number, user in enumerate((CONFIGURED, DELIVERED), 1):
            PendingChatInjection.record(
                channel=CHANNEL,
                slack_ts=f"{number}.0",
                text="hi",
                overlay=OVERLAY_NAME,
                context=DmContext(user_id=user),
            )

        with without_hook("owner_identity"):
            owned = PendingChatInjection.objects.sent_by_owners({OVERLAY_NAME: CONFIGURED})

        assert set(owned.values_list("user_id", flat=True)) == {CONFIGURED}

    def test_the_delivery_id_is_an_admin_to_the_answer_cycle(self) -> None:
        assert asker_level(DELIVERED, backend_of(CONFIGURED)) is AskerLevel.ADMIN

    def test_without_the_hook_the_delivery_id_is_unknown_to_the_answer_cycle(self) -> None:
        with without_hook("owner_identity"):
            assert asker_level(DELIVERED, backend_of(CONFIGURED)) is AskerLevel.UNKNOWN

    def test_the_delivery_id_answers_a_card_in_its_own_dm(self) -> None:
        assert is_question_addressee(self.a_card_in_the_delivery_dm(), DELIVERED, backend_of(CONFIGURED)) is True

    def test_without_the_hook_the_delivery_id_does_not_answer_a_card(self) -> None:
        with without_hook("owner_identity"):
            assert is_question_addressee(self.a_card_in_the_delivery_dm(), DELIVERED, backend_of(CONFIGURED)) is False

    def test_a_refused_tap_is_logged_with_what_it_did_in_place_of_the_core_line(self) -> None:
        self.a_card_in_the_delivery_dm()

        with self.assertLogs(TAP_LOGGER, logging.WARNING) as logged, self.assertNoLogs(CORE_LOGGER, logging.WARNING):
            assert answer_from_click(self.tap("U0STRANGER"), backend=backend_of(CONFIGURED)) is False

        assert "owner-question tap not-the-owner" in logged.output[0]

    def test_without_the_hook_a_refused_tap_keeps_the_core_line_and_nothing_more(self) -> None:
        self.a_card_in_the_delivery_dm()

        with (
            without_hook("owner_identity"),
            self.assertLogs(CORE_LOGGER, logging.WARNING) as logged,
            self.assertNoLogs(TAP_LOGGER, logging.INFO),
        ):
            assert answer_from_click(self.tap("U0STRANGER"), backend=backend_of(CONFIGURED)) is False

        assert f"Refused a tap on the card at message {CARD_TS}" in logged.output[0]

    def test_failing_overlay_discovery_leaves_core_to_compare_the_owner(self) -> None:
        PendingChatInjection.record(
            channel=CHANNEL, slack_ts="1.0", text="hi", overlay=OVERLAY_NAME, context=DmContext(user_id=DELIVERED)
        )

        with discovery_failing():
            assert configured_owner_id(backend_of("")) == ""
            assert [is_the_owner(user, CONFIGURED) for user in (CONFIGURED, DELIVERED)] == [True, False]
            assert answer_from_click({}, backend=backend_of(CONFIGURED)) is False
            assert not PendingChatInjection.objects.sent_by_owners({OVERLAY_NAME: CONFIGURED}).exists()


class TestATapNeverEndsWithoutAnOutcome(TestCase):
    def setUp(self) -> None:
        self.enterContext(delivered_to_the_owner())
        options = [{"label": "Yes", "description": "Go ahead."}]
        self.card = DeferredQuestion.objects.create(
            question="Can I ship?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps(options),
            slack_channel=CHANNEL,
            slack_ts=CARD_TS,
        )

    def tap(self, user: str = CONFIGURED) -> dict[str, object]:
        return {
            "user": {"id": user},
            "channel": {"id": CHANNEL},
            "message": {"ts": CARD_TS},
            "actions": [
                {"action_id": "owner-question-option-1", "value": "1", "text": {"type": "plain_text", "text": "Yes"}}
            ],
        }

    def outcomes(self, payload: dict[str, object], backend: SimpleNamespace) -> list[str]:
        with self.assertLogs(TAP_LOGGER, logging.INFO) as logged:
            assert answer_from_click(payload, backend=backend) is False
        self.card.refresh_from_db()
        assert self.card.is_pending
        return [
            line.split("owner-question tap ")[1].split(":")[0]
            for line in logged.output
            if "owner-question tap " in line
        ]

    def test_a_dm_lookup_that_raises_refuses_the_tap_with_one_named_outcome(self) -> None:
        def unreachable(_user: str) -> str:
            msg = "slack is down"
            raise RuntimeError(msg)

        refused = self.outcomes(self.tap(DELIVERED), SimpleNamespace(user_id=CONFIGURED, open_dm=unreachable))

        assert refused == ["identity-unavailable"]

    def test_an_owner_id_that_resolves_to_nothing_refuses_the_tap_by_name(self) -> None:
        with patch.object(question_answers, "resolve_user_id", return_value=""):
            refused = self.outcomes(self.tap("U0STRANGER"), backend_of(""))

        assert refused == ["no-owner-id"]

    def test_a_payload_of_the_wrong_shape_is_one_named_outcome_not_a_crash(self) -> None:
        shapes = [
            {"user": "U0STRANGER", "actions": [{"action_id": "owner-question-option-1", "value": "1"}]},
            {"actions": "owner-question-option-1"},
            {"actions": [{"action_id": "owner-question-option-1", "value": "1"}], "message": ["ts"]},
        ]

        refused = [self.outcomes(shape, backend_of(CONFIGURED)) for shape in shapes]

        assert refused == [["malformed"]] * 3

    def test_the_outcome_is_logged_before_the_answer_callback_runs(self) -> None:
        def explode(_applied: DeferredQuestion) -> None:
            msg = "the callback failed"
            raise RuntimeError(msg)

        with self.assertLogs(TAP_LOGGER, logging.INFO) as logged, pytest.raises(RuntimeError):
            answer_from_click(self.tap(), backend=backend_of(CONFIGURED), on_answer=explode)

        assert ["recorded" in line for line in logged.output] == [True]
