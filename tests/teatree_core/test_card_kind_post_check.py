"""Every card on the closed list reaches an admin; a row of no kind is never posted, and that is reported by id only."""

import dataclasses
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core import notify_targets, send_proxy
from teatree.core.factory.report import ReportKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.waiting import gather_owner_waiting
from teatree.types import AdminCardKind
from tests._owner_channel import OWNER_CARD, admin_channel_set
from tests.teatree_core._reporting_surface import open_surface

QUESTION = "Should the factory rename the staging database?"
CHANNEL = "C-ADMIN"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000001"}
    backend.fetch_thread_replies.return_value = [{"ts": "1700000000.000001", "text": "header"}]
    backend.get_permalink.return_value = "https://slack.example/archives/D-DM/p1700000000000001"
    return backend


def _card(decision: AdminDecision) -> DeferredQuestion:
    card = dataclasses.replace(OWNER_CARD, decision=decision)
    return DeferredQuestion.record(QUESTION, card=card, composed=True, dedupe_marker=f"{decision}:1")


def _no_kind_row() -> DeferredQuestion:
    """A pending admin row whose card names no decision and whose marker opens with no kind of the table."""
    row = _card(AdminDecision.CREDENTIALS)
    row.evidence = {key: value for key, value in row.evidence.items() if key != "decision"}
    row.dedupe_marker = "producer-ask:1"
    row.save(update_fields=["evidence", "dedupe_marker"])
    return row


class TestTheClosedList(TestCase):
    @pytest.fixture(autouse=True)
    def _reporting(self) -> Iterator[None]:
        for _clock, recorder in open_surface():
            self.events = recorder.events
            with admin_channel_set():
                yield

    def _refusals(self) -> list[dict]:
        return [event for event in self.events if event["tags"]["kind"] == ReportKind.CARD_KIND_REFUSED]

    def test_a_card_of_every_decision_reaches_an_admin_as_on_main(self) -> None:
        rows = [_card(decision) for decision in AdminDecision]

        delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        assert delivered == len(rows)
        assert self._refusals() == []
        for row in rows:
            row.refresh_from_db()
            assert (bool(row.slack_ts), row.audience) == (True, DeferredQuestion.Audience.ADMIN_QUESTION)

    def test_a_row_of_no_kind_is_withheld_and_never_reaches_an_admin(self) -> None:
        row = _no_kind_row()
        backend = _backend()

        delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 0
        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.slack_ts == ""

    def test_the_refusal_is_one_error_report_with_ids_only(self) -> None:
        row = _no_kind_row()

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        refusals = self._refusals()
        assert [event["level"] for event in refusals] == ["error"]
        assert refusals[0]["contexts"]["factory"]["subject"] == str(row.pk)
        assert QUESTION not in str(refusals[0])

    def test_a_hard_limit_card_is_posted_and_reports_nothing(self) -> None:
        _card(AdminDecision.CREDENTIALS)
        backend = _backend()

        delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 1
        assert self._refusals() == []

    def test_a_start_card_still_posts_though_its_decision_is_a_product_scope(self) -> None:
        DeferredQuestion.record(
            QUESTION,
            card=dataclasses.replace(OWNER_CARD, decision=AdminDecision.PRODUCT_SCOPE),
            composed=True,
            dedupe_marker=f"{AdminCardKind.START}41",
        )

        delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=_backend())

        assert delivered == 1

    def test_the_waiting_list_names_every_card_that_can_reach_an_admin(self) -> None:
        cards = [_card(decision) for decision in AdminDecision]

        assert [entry.row_id for entry in gather_owner_waiting()] == [row.pk for row in cards]


class TestTheHardLimitKindsShareTheAdminChannel(TestCase):
    def test_a_credentials_card_lands_in_the_configured_channel_and_in_no_private_chat(self) -> None:
        _card(AdminDecision.CREDENTIALS)
        backend = _backend()

        with (
            patch.object(notify_targets, "admin_card_channel", return_value=CHANNEL),
            patch.object(send_proxy, "_safe_allowlist_check", return_value=True),
        ):
            delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 1
        assert {call.kwargs["channel"] for call in backend.post_message.call_args_list} == {CHANNEL}
        backend.open_dm.assert_not_called()
