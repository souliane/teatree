"""A review that fails only rubric rows grading the plan is recorded as a HOLD that one planning pass answers."""

import re

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import (
    DeferredQuestion,
    Finding,
    ReviewHoldDisposition,
    ReviewVerdict,
    Rubric,
    RubricCriterion,
    Task,
    Ticket,
)
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.review_target import pin_review_attempt_head
from teatree.core.models.review_verdict import HeadVerdictState
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER
from teatree.core.models.self_review import SelfReview
from teatree.core.models.types import AdequacySection, PlanAdequacy
from tests.teatree_agents.test_review_envelope_recorder import (
    _BASE,
    _CITATION,
    _HEAD,
    _PR_ID,
    _SLUG,
    _author_ticket,
    _criteria,
    _envelope,
    _reviewing_task_via_dispatch,
    _second_reviewing_task_at,
    _with_current_hashes,
)

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

LIVE_MEASUREMENT = PHASE_CRITERIA["planning"]
PLAN_PROCESS_ROW = "the plan cites a measurement taken at the reviewed head"
BEHAVIOUR_ROW = "the recorder stamps every returned grade"


def _plan_content(*items: object) -> PlanAdequacy:
    return PlanAdequacy(
        design=AdequacySection(content="the producer records the reviewer's grades"),
        integration_seams=AdequacySection(content=["src/teatree/agents/review_envelope_recorder.py"]),
        edge_cases=AdequacySection(content=["a PR no ticket owns"]),
        test_strategy=AdequacySection(content="this module"),
        acceptance_criteria=AdequacySection(content=list(items)),  # ty: ignore[invalid-argument-type]
    )


def _ticket_graded_on_its_plan(*plan_rows: object, intake_rows: tuple[str, ...] = ()) -> Ticket:
    ticket = _author_ticket(criteria=None)
    PlanArtifact.record(
        ticket=ticket,
        plan_text="produce the grades from the reviewing envelope",
        recorded_by="planner",
        base_sha=_BASE,
        adequacy=_plan_content(*plan_rows),
    )
    if intake_rows:
        Rubric.add_criteria(ticket, list(intake_rows))
    return ticket


def _grades(*failed: int, total: int) -> list[dict[str, object]]:
    return _with_current_hashes(
        [
            {"ordinal": ordinal, "status": "fail", "rationale": "unmet"}
            if ordinal in failed
            else {"ordinal": ordinal, "status": "pass", "rationale": _CITATION}
            for ordinal in range(total)
        ]
    )


def _planning_tasks(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(phase="planning"))


def _planning_ticket() -> Ticket:
    return _ticket_graded_on_its_plan(
        LIVE_MEASUREMENT, {"text": PLAN_PROCESS_ROW, "kind": "process"}, {"text": BEHAVIOUR_ROW, "kind": "behaviour"}
    )


class TestAMergeSafeVerdictFailingOnlyPlanningRows(TestCase):
    def test_is_recorded_as_a_hold_naming_the_rows_and_routes_one_planning_task(self) -> None:
        ticket = _planning_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(
            task, _envelope(grades=_grades(0, 1, total=3), verdict="merge_safe"), phase="reviewing"
        )

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert "#0, #1" in recorded.structured_findings[0].summary
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.FAIL,
            RubricCriterion.Status.FAIL,
            RubricCriterion.Status.PASS,
        ]
        [planning] = _planning_tasks(ticket)
        assert "#0, #1" in planning.execution_reason
        assert "measurement of the live system with its venue named" in planning.execution_reason
        assert _HEAD in planning.execution_reason
        assert not ticket.tasks.filter(phase="coding").exists()
        assert Ticket.objects.get(pk=ticket.pk).extra["planning_handoff"]["phase"] == "reviewing"

    def test_reads_back_as_a_planning_hold_that_mints_no_coding_rework(self) -> None:
        ticket = _planning_ticket()
        task = _reviewing_task_via_dispatch()
        record_result_envelope(task, _envelope(grades=_grades(0, 1, total=3)), phase="reviewing")

        review = SelfReview.of_task(task)

        assert review is not None
        assert review.is_hold
        assert review.is_planning_hold
        assert not DeferredQuestion.objects.exists()
        assert not ticket.tasks.filter(phase="coding").exists()

    def test_a_second_planning_only_hold_at_the_same_head_mints_no_task_and_asks_nobody(self) -> None:
        ticket = _planning_ticket()
        first = _reviewing_task_via_dispatch()
        record_result_envelope(first, _envelope(grades=_grades(0, 1, total=3)), phase="reviewing")
        [planning] = _planning_tasks(ticket)
        Task.objects.filter(pk=planning.pk).update(status=Task.Status.COMPLETED)

        second = _second_reviewing_task_at(first, _HEAD)
        attempt = record_result_envelope(
            second, _envelope(grades=_grades(0, 1, total=3), reviewer=""), phase="reviewing"
        )

        assert attempt.error == ""
        assert len(_planning_tasks(ticket)) == 1
        assert not ticket.tasks.filter(phase="coding").exists()
        assert not DeferredQuestion.objects.exists()


class TestAnyOtherFailingRowIsAHoldThatMintsNoPlanningTask(TestCase):
    def _assert_held_for_rework(self, ticket: Ticket, grades: list[dict[str, object]]) -> None:
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(grades=grades), phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert "graded FAIL" in recorded.structured_findings[0].summary
        assert not _planning_tasks(ticket)

    def test_a_planning_row_failing_beside_a_behaviour_row(self) -> None:
        self._assert_held_for_rework(_planning_ticket(), _grades(0, 2, total=3))

    def test_a_process_row_taken_from_the_issue_and_not_the_plan(self) -> None:
        ticket = _ticket_graded_on_its_plan(
            {"text": BEHAVIOUR_ROW, "kind": "behaviour"}, intake_rows=("[process] the plan is reviewed by a person",)
        )
        self._assert_held_for_rework(ticket, _grades(1, total=2))

    def test_a_plan_derived_behaviour_row_that_names_the_plan(self) -> None:
        ticket = _ticket_graded_on_its_plan(
            {"text": "the recorder follows the plan of the ticket", "kind": "behaviour"}
        )
        self._assert_held_for_rework(ticket, _grades(0, total=1))

    def test_a_plan_derived_process_row_about_the_pipeline(self) -> None:
        ticket = _ticket_graded_on_its_plan({"text": "the lint job is green on the reviewed head", "kind": "process"})
        self._assert_held_for_rework(ticket, _grades(0, total=1))


class TestTheAmendedPlanReturnsToReview(TestCase):
    def test_completing_the_planning_task_mints_the_handoff_self_review_and_no_coding_task(self) -> None:
        ticket = _planning_ticket()
        review = _reviewing_task_via_dispatch()
        record_result_envelope(review, _envelope(grades=_grades(0, 1, total=3)), phase="reviewing")
        [planning] = _planning_tasks(ticket)

        planning.claim(claimed_by="headless-planner")
        planning.complete()

        [next_review] = ticket.tasks.filter(phase="reviewing").exclude(pk=review.pk)
        assert next_review.parent_task_id == planning.pk
        assert "grade only the rubric rows the HOLD names" in next_review.execution_reason
        assert not ticket.tasks.filter(phase="coding").exists()
        assert "planning_handoff" not in Ticket.objects.get(pk=ticket.pk).extra


def _identity_in_the_brief(task: Task) -> str:
    (assigned,) = set(re.findall(r'"reviewer_identity": "([^"]+)"', "\n".join(phase_specific_lines(task, []))))
    return assigned


def _fail_an_older_task(ticket: Ticket) -> Task:
    return Task.objects.create(
        ticket=ticket,
        session=ticket.sessions.first(),
        phase="coding",
        status=Task.Status.FAILED,
        execution_reason="the coding run crashed before it pushed",
    )


def _recorded_planning_hold(*, reviewer: str = "first-reviewer") -> ReviewVerdict:
    return ReviewVerdict.record(
        pr_id=_PR_ID,
        slug=_SLUG,
        reviewed_sha=_HEAD,
        verdict="hold",
        reviewer_identity=reviewer,
        ticket=_author_ticket(criteria=None),
        findings=[Finding(severity="major", kind="blocking", summary="rows grade the plan", basis="planning")],
    )


class TestThePlanHoldIsAnsweredByTheReviewTheAmendedPlanReturnsTo(TestCase):
    def test_the_handoff_review_runs_under_its_own_identity_and_clears_the_hold_with_no_owner_card(self) -> None:
        ticket = _planning_ticket()
        ticket.merge_extra(set_keys={"reviewed_sha": _HEAD})
        _fail_an_older_task(ticket)
        assert not ticket.is_settled
        original = _reviewing_task_via_dispatch()
        held_identity = _identity_in_the_brief(original)
        record_result_envelope(
            original, _envelope(grades=_grades(0, 1, total=3), reviewer=held_identity), phase="reviewing"
        )
        hold = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD, verdict="hold")
        assert hold.reviewer_identity == held_identity
        assert not DeferredQuestion.objects.exists()

        [planning] = _planning_tasks(ticket)
        planning.claim(claimed_by="headless-planner")
        planning.complete()

        [handoff] = ticket.tasks.filter(phase="reviewing")
        assert handoff.parent_task_id == planning.pk
        assert not DeferredQuestion.objects.exists()
        handoff.claim(claimed_by="headless-reviewer")
        answering_identity = _identity_in_the_brief(handoff)
        pin_review_attempt_head(handoff)
        assert answering_identity != held_identity
        answer = _envelope(grades=_grades(total=3), reviewer=answering_identity)
        verdict = answer["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["hold_dispositions"] = [
            {
                "hold_id": hold.pk,
                "points": [
                    {
                        "index": 0,
                        "classification": "disproved_premise",
                        "citation": "the amended plan now cites the live measurement taken at the reviewed head",
                    }
                ],
            }
        ]

        attempt = record_result_envelope(handoff, answer, phase="reviewing")

        assert attempt.error == "", attempt.error
        (cleared,) = ReviewHoldDisposition.objects.filter(hold=hold)
        assert [point["classification"] for point in cleared.points] == ["disproved_premise"]
        assert cleared.clearing_verdict.reviewer_identity == answering_identity
        assert ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) == []
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.MERGE_SAFE
        assert not DeferredQuestion.objects.exists()


class TestAnUnrelatedFailedTaskStillHoldsBackAPlanningTaskThatIsNotTheHandoff(TestCase):
    def _tasks_minted_by_a_completed_planning_task(self, *, failed_task_before: bool) -> list[Task]:
        ticket = _planning_ticket()
        if failed_task_before:
            _fail_an_older_task(ticket)
        planning = ticket.schedule_planning(intent=f"{PLANNING_HOLD_MARKER} head={_HEAD}")
        planning.claim(claimed_by="headless-planner")
        planning.complete()
        return list(ticket.tasks.filter(pk__gt=planning.pk))

    def test_with_no_failed_task_it_mints_the_planned_work(self) -> None:
        assert self._tasks_minted_by_a_completed_planning_task(failed_task_before=False)

    def test_with_an_older_failed_task_it_mints_nothing(self) -> None:
        assert not self._tasks_minted_by_a_completed_planning_task(failed_task_before=True)


class TestAPlanHoldStaysStandingUntilItsAmendedPlanIsReviewed(TestCase):
    def test_a_refused_pass_over_the_standing_plan_hold_leaves_the_hold_standing(self) -> None:
        first_task = _reviewing_task_via_dispatch()
        hold = _recorded_planning_hold()

        refused = record_result_envelope(
            _second_reviewing_task_at(first_task, _HEAD),
            _envelope(grades=_grades(total=3), reviewer="second-reviewer"),
            phase="reviewing",
        )

        assert "unanswered" in refused.error
        assert ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) == [hold]
