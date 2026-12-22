# test-path: cross-cutting — drives `questions record` and the record seam through the open-card rule.
"""A ticket holds one open planning card: a planning run asks what it needs once and carries on provisionally."""

import json
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import Session, Task
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.question_text import needs_input_marker
from tests._owner_channel import owner_card
from tests.factories import planned_ticket
from tests.teatree_core.management.commands.test_questions_record_card import _record

OPTIONS = [
    {"label": "Exclude them", "description": "I continue without them.", "recommended": True},
    {"label": "Include them", "description": "I include them."},
]
ARCHIVED = "Should the export include archived entries?"
DRAFTS = "Should the export include drafts?"
EXTRA = "Also decide the export format"
TOKEN = "May the export job read the archive credential?"


def _planning(
    question: str, ticket_pk: int, name: str, *, quote: str = "", decision: str = "architecture"
) -> tuple[int, str, str]:
    flags = (
        "--dedupe-marker",
        f"planning:{ticket_pk}:{name}",
        "--decision",
        decision,
        "--checked",
        "The specification does not describe it.",
        "--why",
        "The plan needs a provisional default.",
        "--blocker",
        "The decision is not documented.",
        "--subject-title",
        "The export plan",
        "--options",
        json.dumps(OPTIONS),
        *(("--proposed-text", quote) if quote else ()),
    )
    return _record(question, *flags)


def _open_cards() -> list[str]:
    return [row.question for row in DeferredQuestion.owner_pending().order_by("pk")]


class TestAPlanningRunAsksOnce(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()
        invoking = patch("teatree.core.management.commands.questions.resolve_invoking_ticket")
        invoking.start().return_value = self.ticket
        self.addCleanup(invoking.stop)

    def test_a_second_question_while_the_first_is_open_raises_no_card_and_names_the_open_one(self) -> None:
        first_code, _out, _err = _planning(ARCHIVED, self.ticket.pk, "archived", quote=f"{EXTRA}: I suggest CSV.")
        open_card = DeferredQuestion.owner_pending().get()

        code, out, err = _planning(DRAFTS, self.ticket.pk, "drafts")

        assert (first_code, code, out) == (0, 2, "")
        assert f"#{open_card.pk}" in err
        assert "provisional" in err
        assert _open_cards() == [ARCHIVED]

    def test_a_question_only_the_owner_decides_is_never_held_back_but_its_open_card_holds_the_next(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived")

        code, _out, err = _planning(TOKEN, self.ticket.pk, "token", decision="credentials")
        assert (code, err) == (0, "")
        assert _open_cards() == [ARCHIVED, TOKEN]

        archived = DeferredQuestion.owner_pending().get(question=ARCHIVED)
        assert archived.apply_answer("Exclude them", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        token = DeferredQuestion.owner_pending().get()
        code, _out, err = _planning(DRAFTS, self.ticket.pk, "drafts")

        assert code == 2
        assert f"#{token.pk}" in err
        assert _open_cards() == [TOKEN]

    def test_the_open_card_carries_the_other_decisions_the_run_listed_in_it(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived", quote=f"{EXTRA}: I suggest CSV.")

        assert EXTRA in DeferredQuestion.owner_pending().get().evidence["quoted"]

    def test_the_same_question_asked_again_is_the_open_card_returned_not_a_refusal(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived")

        code, out, _err = _planning(ARCHIVED, self.ticket.pk, "archived")

        assert code == 0
        assert f"recorded #{DeferredQuestion.owner_pending().get().pk}." in out

    def test_once_the_open_card_is_answered_the_next_planning_question_is_raised(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived")
        open_card = DeferredQuestion.owner_pending().get()
        assert open_card.apply_answer("Exclude them", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        code, _out, err = _planning(DRAFTS, self.ticket.pk, "drafts")

        assert (code, err) == (0, "")
        assert _open_cards() == [DRAFTS]

    def test_another_tickets_planning_card_is_not_held_back(self) -> None:
        other = planned_ticket()
        _planning(ARCHIVED, self.ticket.pk, "archived")

        with patch("teatree.core.management.commands.questions.resolve_invoking_ticket", return_value=other):
            code, _out, _err = _planning(DRAFTS, other.pk, "drafts")

        assert code == 0
        assert _open_cards() == [ARCHIVED, DRAFTS]

    def test_a_ticket_whose_number_starts_with_the_same_digits_is_another_ticket(self) -> None:
        _planning(ARCHIVED, 1, "archived")

        code, _out, _err = _planning(DRAFTS, 10, "drafts")

        assert code == 0
        assert _open_cards() == [ARCHIVED, DRAFTS]

    def test_a_planning_phase_task_that_stops_on_a_card_is_held_by_the_open_planning_card_too(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived")
        planner = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="planning"
        )

        with pytest.raises(DeferredQuestionError) as refused:
            DeferredQuestion.record(
                DRAFTS,
                parked_task=planner,
                dedupe_marker=needs_input_marker(self.ticket.pk, DRAFTS),
                card=owner_card(AdminDecision.ARCHITECTURE),
            )

        assert "planning card" in str(refused.value)
        assert _open_cards() == [ARCHIVED]

    def test_a_task_of_another_phase_is_not_held_by_the_open_planning_card(self) -> None:
        _planning(ARCHIVED, self.ticket.pk, "archived")
        coder = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="coding"
        )

        DeferredQuestion.record(
            DRAFTS,
            parked_task=coder,
            dedupe_marker=needs_input_marker(self.ticket.pk, DRAFTS),
            card=owner_card(AdminDecision.ARCHITECTURE),
        )

        assert _open_cards() == [ARCHIVED, DRAFTS]
