import contextlib
import io

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.task_relevance import (
    IRRELEVANT_CELLS,
    MERGE_FIX_ROUND_MARKER,
    RUBRIC_GRADING_MARKER,
    IrrelevantCell,
)
from teatree.core.models import Task, Ticket
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.review_checkout import GATE_REVIEW_REASON_PREFIX
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER
from teatree.core.models.task_phase_disposition import REPLAN_MARKER
from tests.factories import planned_ticket

_KEEPING_REASONS = {
    "kept_for_merge_fix": f"{MERGE_FIX_ROUND_MARKER} fix the merge findings",
    "kept_for_rubric_grading": f"{RUBRIC_GRADING_MARKER} grade the rubric",
    "kept_for_gate_review": f"{GATE_REVIEW_REASON_PREFIX} review this head",
    "kept_for_planning_hold": f"{PLANNING_HOLD_MARKER} plan the held rows",
    "kept_for_replan": f"{REPLAN_MARKER} carry out the amended plan",
}


def _ticket(cell: IrrelevantCell) -> Ticket:
    return planned_ticket(overlay="test", role=cell.role, state=cell.state)


def _mint(cell: IrrelevantCell, reason: str = "do the work") -> Task:
    return create_phase_task(_ticket(cell), phase=cell.phase, agent_id=cell.phase, reason=reason)


class TestTheMintRefusesWhatTheRelevanceRuleWouldRetire(TestCase):
    def test_every_irrelevant_cell_is_refused_with_its_reason_and_no_row(self) -> None:
        assert IRRELEVANT_CELLS
        for cell in IRRELEVANT_CELLS:
            with self.subTest(cell=cell), pytest.raises(TaskMintRefusedError, match=cell.reason):
                _mint(cell)
        assert Task.objects.count() == 0

    def test_every_keeping_marker_is_admitted(self) -> None:
        kept = [(cell, flag) for cell in IRRELEVANT_CELLS for flag in _KEEPING_REASONS if getattr(cell, flag)]
        assert {flag for _, flag in kept} == set(_KEEPING_REASONS)
        for cell, flag in kept:
            with self.subTest(cell=cell, flag=flag):
                assert _mint(cell, _KEEPING_REASONS[flag]).status == Task.Status.PENDING

    def test_a_held_rework_is_admitted(self) -> None:
        cell = next(cell for cell in IRRELEVANT_CELLS if cell.kept_while_held)
        ticket = _ticket(cell)
        review = ticket.schedule_review(reason=f"{GATE_REVIEW_REASON_PREFIX} review this head")
        Task.objects.filter(pk=review.pk).update(status=Task.Status.COMPLETED)
        verdict = {"verdict": "hold", "findings": [{"finding": "a blocking defect", "severity": "blocker"}]}
        review.attempts.create(exit_code=0, result={"review_verdict": verdict})

        task = create_phase_task(ticket, phase=cell.phase, agent_id=cell.phase, reason="fix the held findings")

        assert task.status == Task.Status.PENDING


class TestTasksCreateRefusesAtCreation(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(
            overlay="test", issue_url="https://example.com/issues/2", state=Ticket.State.REVIEW_REQUESTED
        )

    def _create(self, reason: str, *extra: str) -> str:
        err = io.StringIO()
        with contextlib.suppress(SystemExit):
            call_command("tasks", "create", self.ticket.pk, *extra, phase="coding", reason=reason, stderr=err)
        return err.getvalue()

    def test_a_coding_task_past_its_phase_is_refused_with_the_reason(self) -> None:
        assert "past the coding phase" in self._create("reword the docstring")
        assert Task.objects.count() == 0

    def test_a_merge_fix_round_is_created(self) -> None:
        self._create(f"{MERGE_FIX_ROUND_MARKER} fix the merge findings")

        assert Task.objects.filter(phase="coding", status=Task.Status.PENDING).count() == 1

    def test_a_second_open_task_is_refused_naming_the_first(self) -> None:
        self._create(f"{MERGE_FIX_ROUND_MARKER} fix the merge findings")
        first = Task.objects.get()

        assert f"TODO-{first.pk} is already queued" in self._create(f"{MERGE_FIX_ROUND_MARKER} fix them again")
        assert Task.objects.count() == 1
