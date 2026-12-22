import json
from typing import cast

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.rubric_gate import RubricNotSatisfiedError, check_rubric_satisfied
from teatree.core.models import Rubric, Session, Ticket
from teatree.core.models.rubric import PHASE_CRITERIA

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

_SHA = "a" * 40
_FORMER_FIX_CRITERION = "a RED pin exists and was observed failing before the fix"
_FORMER_CODING_CRITERION = "changed behaviour is asserted by a test that fails without the change"
_UNSEEDED_TEXTS = (_FORMER_CODING_CRITERION, _FORMER_FIX_CRITERION)
_SEEDED_PHASES = ("planning", "design", "investigation")
_CODING_SPELLINGS = ("coding", "code", " Coding ")
_FIX_SPELLINGS = ("fix", " Fix ")


def _ticket() -> Ticket:
    return Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)


def _enter(ticket: Ticket, *phases: str) -> None:
    session = Session.objects.create(ticket=ticket)
    for phase in phases:
        session.visit_phase(phase)


def _criteria(ticket: Ticket) -> list[str]:
    rubric = Rubric.objects.active_for_ticket(ticket)
    return [] if rubric is None else [criterion.text for criterion in rubric.criteria.all()]


class TestEnteringAPhaseThatHasACriterionStillSeedsIt(TestCase):
    def test_planning_design_and_investigation_each_add_their_own_text(self) -> None:
        for phase in _SEEDED_PHASES:
            with self.subTest(phase=phase):
                ticket = _ticket()
                _enter(ticket, phase)
                assert _criteria(ticket) == [PHASE_CRITERIA[phase]]


class TestEnteringTheCodingOrFixPhaseSeedsNothing(TestCase):
    def test_no_spelling_of_either_phase_gives_the_ticket_a_rubric(self) -> None:
        for phase in (*_CODING_SPELLINGS, *_FIX_SPELLINGS):
            with self.subTest(phase=phase):
                ticket = _ticket()
                _enter(ticket, phase)
                assert Rubric.objects.active_for_ticket(ticket) is None

    def test_a_walk_through_planning_coding_and_fix_leaves_only_the_planning_criterion(self) -> None:
        ticket = _ticket()
        session = Session.objects.create(ticket=ticket)
        for phase in ("planning", "coding", "fix", "testing", "reviewing", "coding"):
            session.visit_phase(phase)
            with self.subTest(after=phase):
                assert _criteria(ticket) == [PHASE_CRITERIA["planning"]]

    def test_a_criterion_removed_from_a_rubric_is_not_added_back_when_coding_is_entered_again(self) -> None:
        ticket = _ticket()
        rubric = Rubric.populate(ticket, [PHASE_CRITERIA["planning"], _FORMER_CODING_CRITERION])
        rubric.criteria.filter(text=_FORMER_CODING_CRITERION).delete()

        _enter(ticket, "coding")

        assert _criteria(ticket) == [PHASE_CRITERIA["planning"]]


class TestARubricThatAlreadyExistsIsLeftAsItIs(TestCase):
    def test_both_old_texts_and_an_operators_own_criterion_survive_entering_coding_and_fix(self) -> None:
        ticket = _ticket()
        own = "the nightly import reports its row count"
        Rubric.populate(ticket, [*_UNSEEDED_TEXTS, own])

        _enter(ticket, "coding", "fix")

        assert _criteria(ticket) == [*_UNSEEDED_TEXTS, own]


class TestATrivialTicketThatSkippedPlanningStillNeedsARubricToMerge(TestCase):
    def _after_coding_and_skip_planning(self) -> Ticket:
        ticket = _ticket()
        _enter(ticket, "coding")
        call_command("ticket", "skip-planning", str(ticket.pk), "--reason", "one-line typo fix")
        ticket.refresh_from_db()
        return ticket

    def test_it_carries_no_rubric_and_the_merge_gate_still_refuses_it(self) -> None:
        ticket = self._after_coding_and_skip_planning()

        assert Rubric.objects.active_for_ticket(ticket) is None
        with pytest.raises(RubricNotSatisfiedError, match="no rubric is recorded"):
            check_rubric_satisfied(ticket, _SHA, transition="merge")

    def test_rubric_set_gives_it_a_checklist_a_verifier_must_grade(self) -> None:
        ticket = self._after_coding_and_skip_planning()

        result = cast(
            "dict[str, object]",
            call_command(
                "ticket", "rubric-set", str(ticket.pk), "--criteria-json", json.dumps(["the typo no longer renders"])
            ),
        )

        assert result["criteria_count"] == 1
        with pytest.raises(RubricNotSatisfiedError, match="ungraded"):
            check_rubric_satisfied(ticket, _SHA, transition="merge")
