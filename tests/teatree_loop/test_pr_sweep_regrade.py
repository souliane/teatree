# test-path: cross-cutting — the loop sweep drives the core rubric regrade through a real ticket.
"""The sweep regrades a failed rubric row, at the standing head and once per cause, when what the row grades changed."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import Rubric, Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.review.rubric_grading import RUBRIC_GRADING_MARKER
from tests.teatree_agents.test_review_envelope_recorder import (
    _BASE,
    _CITATION,
    _HEAD,
    _REVIEWER,
    _author_ticket,
    _planned_adequacy,
    _sweep_once,
)

LIVE_MEASUREMENT = PHASE_CRITERIA["planning"]
BEHAVIOUR_ROW = "the recorder stamps every returned grade"
DESCRIPTION_ROW = "[process] the MR description names every persisted-product change"


def _fail(ticket: Ticket, ordinal: int) -> None:
    rubric = Rubric.objects.active_for_ticket(ticket)
    assert rubric is not None
    grades = Rubric.normalize_grades(
        [
            {"ordinal": row.ordinal, "status": "fail" if row.ordinal == ordinal else "pass", "rationale": _CITATION}
            for row in rubric.criteria
        ]
    )
    rubric.apply_grades(grades, grader_identity=_REVIEWER, reviewed_sha=_HEAD)


def _replan(ticket: Ticket) -> PlanArtifact:
    rows = [LIVE_MEASUREMENT, BEHAVIOUR_ROW, "an edge case the amended plan adds"]
    return PlanArtifact.record(
        ticket=ticket,
        plan_text="the plan, amended with the measurement taken at the reviewed head",
        recorded_by="planner",
        base_sha=_BASE,
        adequacy=_planned_adequacy(rows),
    )


def _sweep(description: str = "the first description") -> None:
    with patch("teatree.core.review.rubric_grading.live_description_at", return_value=description):
        _sweep_once(solo_overlay=False, arm=True)


def _regrades(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="reviewing", execution_reason__startswith=RUBRIC_GRADING_MARKER))


class TestAFailedRowIsRegradedWhenWhatItGradesChanges(TestCase):
    def _ticket_failing(self, kind: str) -> Ticket:
        if kind == "description":
            ticket = _author_ticket(criteria=None)
            Rubric.add_criteria(ticket, [DESCRIPTION_ROW, BEHAVIOUR_ROW])
            _fail(ticket, 0)
        else:
            ticket = _author_ticket(criteria=[LIVE_MEASUREMENT, BEHAVIOUR_ROW])
            _fail(ticket, 1 if kind == "behaviour" else 0)
        return ticket

    def _change(self, ticket: Ticket, kind: str) -> str:
        if kind == "description":
            return "the corrected description"
        _replan(ticket)
        return "the first description"

    def _regrade_cycle(self, kind: str, *, regraded: bool) -> None:
        ticket = self._ticket_failing(kind)
        _sweep()
        assert _regrades(ticket) == [], "an unchanged cause is not regraded"

        description = self._change(ticket, kind)
        _sweep(description)
        _sweep(description)
        assert len(_regrades(ticket)) == int(regraded)

        if regraded:
            [regrade] = _regrades(ticket)
            assert f"@{_HEAD}" in regrade.execution_reason
            Task.objects.filter(pk=regrade.pk).update(status=Task.Status.COMPLETED)
            _fail(ticket, 0)
            _sweep(description)
            assert len(_regrades(ticket)) == 1, "a row that fails again on the same cause is not regraded again"
        row = Ticket.objects.get(pk=ticket.pk)
        assert row.state == Ticket.State.REVIEW_REQUESTED
        assert not row.tasks.filter(phase__in=("coding", "testing")).exists()

    def test_a_new_plan_version_queues_one_independent_regrade_at_the_same_head_and_moves_nothing(self) -> None:
        self._regrade_cycle("plan", regraded=True)

    def test_a_new_description_queues_one_independent_regrade_of_a_description_row(self) -> None:
        self._regrade_cycle("description", regraded=True)

    def test_a_failed_behaviour_row_is_never_regraded_by_a_plan_or_description_change(self) -> None:
        self._regrade_cycle("behaviour", regraded=False)
