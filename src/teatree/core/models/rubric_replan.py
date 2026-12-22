"""The rubric rows a plan produces are derived from the latest plan, not stacked from every plan.

A row counts as the plan's when its text was declared by an earlier plan of the recording ticket
(the same test ``rubric_planning_rows`` uses), so rows an operator, an issue, the RULES.md check or a
phase seed wrote are never touched. Rows are matched on :func:`plan_row_key`; a row the new plan states
keeps its identity and grade, one it no longer states is dropped unless its latest grade is FAIL, and the
phase seed rows stay. A plan that declares no criteria changes nothing, so a re-plan can never empty a rubric.
"""

import re
from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.models.plan_adequacy import declared_acceptance_criteria
from teatree.core.models.rubric import Rubric, RubricCriterion
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.models.rubric_restatement import dropped_rows

if TYPE_CHECKING:
    from teatree.core.models.plan_artifact import PlanArtifact
    from teatree.core.models.ticket import Ticket

FAIL = RubricCriterion.Status.FAIL
PENDING = RubricCriterion.Status.PENDING
_COMMIT_HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
_FORGE_NUMBER = re.compile(r"!\d+\b|\b(?:mr|pr|issue)\s*[!#]?\d+\b|\b(?:issues|merge_requests|pull)/\d+\b")


def plan_row_key(text: str) -> str:
    """*text* minus case, spacing, commit hashes and forge references (!N, MR N, forge URLs), which vary per plan."""
    return " ".join(_FORGE_NUMBER.sub(" ", _COMMIT_HASH.sub(" ", text.lower())).split())


_PHASE_KEYS = frozenset(plan_row_key(text) for text in PHASE_CRITERIA.values())


def derive_plan_rows(artifact: "PlanArtifact", rubric_ticket: "Ticket") -> None:
    latest = declared_acceptance_criteria(artifact.adequacy)
    if not latest:
        return
    planner = artifact.ticket
    earlier = _declared(type(artifact).objects.filter(ticket=planner).exclude(pk=artifact.pk))
    retained = _declared(type(artifact).objects.filter(ticket=rubric_ticket)) if rubric_ticket.pk != planner.pk else ()
    with transaction.atomic():
        _add_missing(rubric_ticket, latest)
        _drop_superseded(rubric_ticket, latest=latest, earlier=earlier, retained=retained)


def _declared(artifacts: "Iterable[PlanArtifact]") -> tuple[str, ...]:
    return tuple(text for artifact in artifacts for text in declared_acceptance_criteria(artifact.adequacy))


def _add_missing(ticket: "Ticket", latest: Iterable[str]) -> None:
    rubric = Rubric.objects.active_for_ticket(ticket)
    stated = {plan_row_key(row.text): row.text for row in rubric.criteria} if rubric is not None else {}
    Rubric.add_criteria(ticket, [stated.setdefault(plan_row_key(text), text) for text in latest])


def _drop_superseded(
    ticket: "Ticket", *, latest: Iterable[str], earlier: Iterable[str], retained: Iterable[str]
) -> None:
    rubric = Rubric.objects.active_for_ticket(ticket)
    if rubric is None:
        return
    stated = {plan_row_key(text) for text in latest}
    superseded = {plan_row_key(text) for text in earlier} - stated - {plan_row_key(text) for text in retained}
    rows_by_key: dict[str, list[RubricCriterion]] = defaultdict(list)
    for row in rubric.criteria:
        rows_by_key[plan_row_key(row.text)].append(row)
    doomed: list[RubricCriterion] = []
    for key, rows in rows_by_key.items():
        if key in _PHASE_KEYS or key not in stated | superseded:
            continue
        survivors = 1 if key in stated else 0
        doomed += [row for row in sorted(rows, key=_survival_order)[survivors:] if row.status != FAIL]
    graded = [row.pk for row in doomed if row.status != PENDING]
    ledger = dropped_rows(RubricCriterion.objects.filter(pk__in=graded), kept=[])
    RubricCriterion.objects.filter(pk__in=[row.pk for row in doomed]).delete()
    if ledger:
        ticket.merge_extra(append_to_lists={"rubric_dropped": [*ledger]})


def _survival_order(row: RubricCriterion) -> tuple[bool, bool, int]:
    return row.status != FAIL, row.status == PENDING, row.ordinal
