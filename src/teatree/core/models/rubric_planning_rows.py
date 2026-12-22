"""The rubric rows that grade the plan, which a planning pass answers and a coding rework cannot.

Two kinds of row qualify: the standing planning criterion every rubric is seeded with, and a
plan-derived process row whose subject is the plan itself. A plan-derived behaviour row, and a
process row an issue's acceptance list produced, grade the code or the delivery and never qualify.
"""

import re
from typing import TYPE_CHECKING

from teatree.core.models.plan_adequacy import CriterionKind, declared_acceptance_criteria
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric import Rubric
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA

if TYPE_CHECKING:
    from teatree.core.models.rubric_grading_rules import GradingScope

PLANNING_HOLD_MARKER = "[planning-rows-hold]"
_PROCESS_PREFIX = f"[{CriterionKind.PROCESS.value}] "
_PLAN_SUBJECT = re.compile(r"\bplan\b", re.IGNORECASE)


def planning_row_ordinals(rubric: Rubric) -> frozenset[int]:
    plan_derived = {
        text
        for artifact in PlanArtifact.objects.filter(ticket=rubric.ticket)
        for text in declared_acceptance_criteria(artifact.adequacy)
    }
    return frozenset(
        criterion.ordinal for criterion in rubric.criteria if _is_planning_row(criterion.text.strip(), plan_derived)
    )


def review_grading_scope(rubric: Rubric | None) -> "GradingScope | None":
    return None if rubric is None else rubric.grading_scope(planning_rows=planning_row_ordinals(rubric))


def _is_planning_row(text: str, plan_derived: set[str]) -> bool:
    if text == PHASE_CRITERIA["planning"]:
        return True
    return (
        text in plan_derived
        and text.startswith(_PROCESS_PREFIX)
        and _PLAN_SUBJECT.search(text.removeprefix(_PROCESS_PREFIX)) is not None
    )
