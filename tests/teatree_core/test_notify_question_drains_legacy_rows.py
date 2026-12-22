"""A row recorded before cards existed is checked where it is sent, and never reaches the owner unplainly.

A row that does not read plainly now is withheld: moved to the internal queue, its posted root made neutral.
"""

import datetime as dt
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core import notify as notify_module
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.notify_payload import owner_question_payload
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from teatree.core.owner_question_message import render_blocks, render_text
from tests._owner_channel import admin_channel_set, legacy_owner_row, owner_card

_CHANNEL = "D0DEMOOWNER"
_JARGON = "Is the acme_only scope profile what you want for the widget bot?"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = _CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
    backend.update_message.return_value = {"ok": True}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    return backend


def _jargon_row(**fields: object) -> DeferredQuestion:
    return legacy_owner_row(_JARGON, **fields)


def _mirrored_jargon_row() -> DeferredQuestion:
    posted_at = timezone.now() - dt.timedelta(hours=3)
    return _jargon_row(slack_channel=_CHANNEL, slack_ts=f"{posted_at.timestamp():.6f}", created_at=posted_at)


def _run(drain: Callable[..., object], backend: MagicMock) -> None:
    with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
        drain(user_id="U0DEMOOWNER", backend=backend)


class TestAJargonRowIsNeverSent(TestCase):
    def _assert_withheld_and_unsent(self, row: DeferredQuestion, backend: MagicMock) -> None:
        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.is_pending
        audit = DeferredQuestionAudit.objects.get(question=row, action="withheld")
        assert "acme_only" in audit.note

    def test_the_first_post_drain_withholds_it(self) -> None:
        row, backend = _jargon_row(), _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        self._assert_withheld_and_unsent(row, backend)

    def test_the_resurface_drain_withholds_it(self) -> None:
        row, backend = _jargon_row(), _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            delivered, total = drain_deferred_questions(user_id="U0DEMOOWNER", backend=backend)

        self._assert_withheld_and_unsent(row, backend)
        assert (delivered, total) == (0, 0)

    def test_the_bump_drain_withholds_it_and_counts_nothing(self) -> None:
        row, backend = _mirrored_jargon_row(), _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            bumped, candidates = reask_escalated_questions(user_id="U0DEMOOWNER", backend=backend)

        self._assert_withheld_and_unsent(row, backend)
        assert (bumped, candidates) == (0, 0)

    def test_a_row_without_a_marker_gets_one_that_names_it(self) -> None:
        row = _jargon_row()

        _run(drain_unmirrored_deferred_questions, _backend())

        row.refresh_from_db()
        assert row.dedupe_marker == f"withheld:{row.pk}"

    def test_a_row_with_a_marker_keeps_it_for_the_ask_again(self) -> None:
        row = _jargon_row(dedupe_marker="profile:acme")

        _run(drain_unmirrored_deferred_questions, _backend())

        row.refresh_from_db()
        assert row.dedupe_marker == "profile:acme"

    def test_a_posted_root_is_replaced_by_the_neutral_line_without_buttons(self) -> None:
        row, backend = _mirrored_jargon_row(), _backend()

        _run(drain_deferred_questions, backend)

        backend.update_message.assert_called_once_with(
            channel=_CHANNEL,
            ts=row.slack_ts,
            text="I will ask this again in plain words.",
            blocks=[
                {"type": "context", "elements": [{"type": "mrkdwn", "text": "I will ask this again in plain words."}]}
            ],
        )

    def test_an_unposted_row_has_no_root_to_replace(self) -> None:
        backend = _backend()
        _jargon_row()

        _run(drain_unmirrored_deferred_questions, backend)

        backend.update_message.assert_not_called()

    def test_a_failed_root_update_never_stops_the_drain(self) -> None:
        backend = _backend()
        backend.update_message.side_effect = RuntimeError("slack is down")
        _mirrored_jargon_row()
        clean = DeferredQuestion.record("Should the acme widget go to production?", card=owner_card(), composed=True)

        _run(drain_unmirrored_deferred_questions, backend)

        clean.refresh_from_db()
        assert clean.slack_ts

    def test_a_row_recorded_with_no_evidence_at_all_is_checked_too(self) -> None:
        row = DeferredQuestion.objects.create(
            question=_JARGON, audience=DeferredQuestion.Audience.ADMIN_QUESTION, composed_at=timezone.now()
        )
        backend = _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_plain_cardless_owner_row_is_withheld(self) -> None:
        row = DeferredQuestion.objects.create(
            question="Should the widget go to production?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            composed_at=timezone.now(),
        )
        backend = _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_a_business_scope_card_can_reach_the_owner(self) -> None:
        row = DeferredQuestion.record(
            "Should the widget go to production?",
            card=owner_card(AdminDecision.PRODUCT_SCOPE),
            composed=True,
            dedupe_marker="planning:1:widget",
        )
        backend = _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        sent_text, _ = owner_question_payload(render_text(row), None, "U0DEMOOWNER")
        assert backend.post_message.call_args_list[0].kwargs["text"] == sent_text
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_a_row_that_says_deferred_in_any_case_is_withheld(self) -> None:
        row, backend = legacy_owner_row("Was the widget DEFERRED while you were away?"), _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL


class TestACompleteCardIsSentThroughTheSameRenderer(TestCase):
    def test_a_clean_row_is_posted_with_one_button_per_option_and_the_ref_line(self) -> None:
        row = DeferredQuestion.record("Should the acme widget go to production?", card=owner_card(), composed=True)
        backend = _backend()

        _run(drain_unmirrored_deferred_questions, backend)

        kwargs = backend.post_message.call_args_list[0].kwargs
        assert (kwargs["text"], kwargs["blocks"]) == owner_question_payload(
            render_text(row), render_blocks(row), "U0DEMOOWNER"
        )
        buttons = [block["accessory"] for block in kwargs["blocks"] if "accessory" in block]
        assert [button["text"]["text"] for button in buttons] == ["Yes", "No"]
        assert kwargs["text"].startswith(f"<@U0DEMOOWNER> ref: question {row.pk}")
        for old in ("Pending question", "deferred", "typed reply", ":question:"):
            assert old not in kwargs["text"]

    def test_a_clean_row_is_never_withheld(self) -> None:
        row = DeferredQuestion.record("Should the acme widget go to production?", card=owner_card(), composed=True)

        _run(drain_unmirrored_deferred_questions, _backend())

        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert not DeferredQuestionAudit.objects.filter(action="withheld").exists()


@pytest.fixture(autouse=True)
def _admin_channel_set() -> Iterator[None]:
    with admin_channel_set():
        yield
