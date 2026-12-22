"""Only the standing planning criterion and a plan-derived process row about the plan count as planning rows."""

from django.test import TestCase

from teatree.core.models import Rubric, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.models.rubric_planning_rows import planning_row_ordinals
from teatree.core.models.types import AdequacySection, PlanAdequacy
from tests.factories import TicketFactory

PROCESS_PLAN_ROW = "the plan cites a measurement taken at the reviewed head"
BEHAVIOUR_PLAN_ROW = "the recorder follows the plan of the ticket"
PIPELINE_ROW = "the lint job is green on the reviewed head"
INTAKE_ROW = "[process] the plan is reviewed by a person"


def _record_plan(ticket: Ticket, *items: object) -> None:
    PlanArtifact.record(
        ticket=ticket,
        plan_text="plan",
        recorded_by="planner",
        base_sha="d" * 40,
        adequacy=PlanAdequacy(
            design=AdequacySection(content="design"),
            integration_seams=AdequacySection(content=["src/x.py"]),
            edge_cases=AdequacySection(content=["edge"]),
            test_strategy=AdequacySection(content="tests"),
            acceptance_criteria=AdequacySection(content=list(items)),  # ty: ignore[invalid-argument-type]
        ),
    )


class TestPlanningRowOrdinals(TestCase):
    def test_names_the_standing_criterion_and_the_plan_process_row_only(self) -> None:
        ticket = TicketFactory()
        _record_plan(
            ticket,
            PHASE_CRITERIA["planning"],
            {"text": PROCESS_PLAN_ROW, "kind": "process"},
            {"text": BEHAVIOUR_PLAN_ROW, "kind": "behaviour"},
            {"text": PIPELINE_ROW, "kind": "process"},
        )
        Rubric.add_criteria(ticket, [INTAKE_ROW])
        rubric = Rubric.objects.active_for_ticket(ticket)

        assert rubric is not None
        assert planning_row_ordinals(rubric) == {0, 1}

    def test_a_rubric_without_a_plan_keeps_only_the_standing_criterion(self) -> None:
        ticket = TicketFactory()
        Rubric.add_criteria(ticket, [PHASE_CRITERIA["planning"], INTAKE_ROW])
        rubric = Rubric.objects.active_for_ticket(ticket)

        assert rubric is not None
        assert planning_row_ordinals(rubric) == {0}
