"""A card whose text the send would refuse is withheld and reported once, never refused again on every pass."""

import dataclasses
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from django.test import TestCase

from teatree.core.factory.report import ReportKind
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions, send_refusals
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm.card_send import send_owner_question
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_CARD, admin_channel_set, colleague_routed
from tests.teatree_core._reporting_surface import open_surface

QUESTION = "Which customer does the e2e run of the widget rollout test?"


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000001"}
    backend.fetch_thread_replies.return_value = [{"ts": "1700000000.000001", "text": "header"}]
    backend.get_permalink.return_value = "https://slack.example/archives/D-DM/p1700000000000001"
    return backend


def _card(*checked: str) -> DeferredQuestion:
    card = dataclasses.replace(OWNER_CARD, checked=checked)
    return DeferredQuestion.record(QUESTION, card=card, composed=True, dedupe_marker=f"text:{len(checked)}")


class _ReportsWithheldCards(TestCase):
    @pytest.fixture(autouse=True)
    def _reporting(self) -> Iterator[None]:
        for _clock, recorder in open_surface():
            self.events = recorder.events
            with admin_channel_set():
                yield

    def _withheld_reports(self) -> list[dict]:
        return [event for event in self.events if event["tags"]["kind"] == ReportKind.CARD_TEXT_REFUSED]


class TestACardTheSendWouldRefuse(_ReportsWithheldCards):
    def test_an_unfilled_placeholder_is_named_before_the_send(self) -> None:
        row = _card("The ticket's labels (Customer - <name>) were read.")

        assert any("<name>" in problem for problem in send_refusals(row))

    def test_a_clean_card_has_nothing_the_send_would_refuse(self) -> None:
        assert send_refusals(_card("No standing answer covers it.")) == []

    def test_it_is_withheld_reported_once_and_never_posted(self) -> None:
        row = _card("The ticket's labels (Customer - <name>) were read.")
        backend = _backend()

        first = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)
        second = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert (first[0], second[0]) == (0, 0)
        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert [event["fingerprint"][1] for event in self._withheld_reports()] == [str(row.pk)]


class TestACardItsColleagueMayNotRead(_ReportsWithheldCards):
    def test_it_is_withheld_reported_once_and_not_tried_again_on_the_next_pass(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card = dataclasses.replace(OWNER_CARD, why="The answer changes what the factory does next.")
        row = DeferredQuestion.record(QUESTION, parked_task=task, card=card, composed=True)
        backend = _backend()

        with colleague_routed():
            first = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)
            second = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert (first, second) == ((0, 0), (0, 0))
        backend.post_message.assert_not_called()
        assert [event["fingerprint"][1] for event in self._withheld_reports()] == [str(row.pk)]


def _section(text: str, **accessory: str) -> RawAPIDict:
    button = {"type": "button", "text": {"type": "plain_text", "text": "Open"}, "action_id": "open", **accessory}
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}, **({"accessory": button} if accessory else {})}


class TestANoticeToItsColleague(_ReportsWithheldCards):
    def _sent(self, carrying: RawAPIDict) -> list[bool]:
        """Whether the same notice reaches the colleague, first with plain blocks, then with *carrying*."""
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        row = DeferredQuestion.record(QUESTION, parked_task=task, card=OWNER_CARD, composed=True)
        backend = _backend()
        with colleague_routed():
            return [
                send_owner_question(
                    QUESTION,
                    key,
                    NotifyOptions(backend=backend, user_id="U_ME", question_id=row.pk, linkify=False, blocks=[block]),
                ).sent
                for key, block in (("plain", _section(f"*{QUESTION}*", value="1")), ("carrying", carrying))
            ]

    def test_a_word_that_opens_a_line_of_its_blocks_is_read(self) -> None:
        assert self._sent(_section(f"*{QUESTION}*\nThe factory picks one if nobody answers.")) == [True, False]

    def test_a_credential_value_only_in_a_button_value_is_refused(self) -> None:
        assert self._sent(_section(f"*{QUESTION}*", value="glpat-fixture-value")) == [True, False]

    def test_a_credential_value_only_in_a_button_link_is_refused(self) -> None:
        assert self._sent(_section(f"*{QUESTION}*", url="https://user:pw-fixture@example.com/api")) == [True, False]

    def test_a_word_only_in_an_action_id_is_not_read_as_wording(self) -> None:
        assert self._sent(_section(f"*{QUESTION}*", action_id="the factory")) == [True, True]
