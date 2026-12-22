"""A HOLD whose FAIL rows all grade the plan is fixed, regraded and cleared with no hand step, whatever its tags."""

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.plan_artifact_recorder import record_returned_plan
from teatree.core.models import DeferredQuestion, Finding, ReviewVerdict, Rubric, Ticket
from teatree.core.models.plan_adequacy import declared_acceptance_criteria
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.review_target import pin_review_attempt_head
from teatree.core.models.review_verdict import HeadVerdictState
from tests.teatree_agents.test_review_envelope_recorder import _BASE, _HEAD, _PR_ID, _SLUG, _reviewing_task_via_dispatch
from tests.teatree_agents.test_review_planning_hold import (
    BEHAVIOUR_ROW,
    LIVE_MEASUREMENT,
    PLAN_PROCESS_ROW,
    _envelope,
    _grades,
    _identity_in_the_brief,
    _plan_content,
    _planning_tasks,
    _planning_ticket,
)

_ROWS_UNMET = "Rubric rows #0 and #1 are unmet: the plan cites no measurement of the live system."


def _hold(finding: Finding, *, grades: list[dict[str, object]], reviewer: str = "cold-reviewer-agent") -> dict:
    held = _envelope(grades=grades, verdict="hold", reviewer=reviewer)
    verdict = held["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["findings"] = [finding.as_dict()]
    return held


class TestAHoldThatFailsOnlyPlanningRows(TestCase):
    def test_is_fixed_regraded_and_cleared_without_a_hand_step_or_a_moved_head(self) -> None:
        ticket = _planning_ticket()
        ticket.merge_extra(set_keys={"reviewed_sha": _HEAD})
        review = _reviewing_task_via_dispatch()
        held_identity = _identity_in_the_brief(review)
        untagged = Finding(severity="major", kind="blocking", summary=_ROWS_UNMET)

        record_result_envelope(
            review, _hold(untagged, grades=_grades(0, 1, total=3), reviewer=held_identity), phase="reviewing"
        )

        hold = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD, verdict="hold")
        [planning] = _planning_tasks(ticket)
        assert "[planning-rows-hold]" in planning.execution_reason
        assert _HEAD in planning.execution_reason

        planning.claim(claimed_by="headless-planner")
        thin_fix = {
            "plan_text": "the plan, now citing the live read taken at the reviewed head",
            "base_sha": _BASE,
            "adequacy": _plan_content(LIVE_MEASUREMENT),
        }
        assert record_returned_plan(planning, thin_fix, phase="planning") == ""  # ty: ignore[invalid-argument-type]
        latest = PlanArtifact.objects.filter(ticket=ticket).order_by("-recorded_at", "-pk").first()
        assert latest is not None
        assert {LIVE_MEASUREMENT, f"[process] {PLAN_PROCESS_ROW}", f"[behaviour] {BEHAVIOUR_ROW}"} <= set(
            declared_acceptance_criteria(latest.adequacy)
        )
        planning.complete()

        [handoff] = ticket.tasks.filter(phase="reviewing")
        assert handoff.parent_task_id == planning.pk
        handoff.claim(claimed_by="headless-reviewer")
        answering_identity = _identity_in_the_brief(handoff)
        pin_review_attempt_head(handoff)
        answer = _envelope(grades=_grades(total=3), reviewer=answering_identity)
        verdict = answer["review_verdict"]
        assert isinstance(verdict, dict)
        citation = "the amended plan now cites the live measurement taken at the reviewed head"
        verdict["hold_dispositions"] = [
            {"hold_id": hold.pk, "points": [{"index": 0, "classification": "disproved_premise", "citation": citation}]}
        ]

        attempt = record_result_envelope(handoff, answer, phase="reviewing")

        assert attempt.error == "", attempt.error
        assert (
            ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
            is HeadVerdictState.MERGE_SAFE
        )
        rubric = Rubric.objects.active_for_ticket(ticket)
        assert rubric is not None
        assert rubric.is_fully_passed_at(_HEAD)
        assert not DeferredQuestion.objects.exists()
        assert not ticket.tasks.filter(phase__in=("coding", "testing")).exists()
        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.REVIEW_REQUESTED

    def _assert_not_routed(self, finding: Finding, *, failed: tuple[int, ...]) -> None:
        ticket = _planning_ticket()
        task = _reviewing_task_via_dispatch()

        record_result_envelope(task, _hold(finding, grades=_grades(*failed, total=3)), phase="reviewing")

        assert _planning_tasks(ticket) == []

    def test_is_not_routed_to_planning_when_a_located_code_finding_blocks_too(self) -> None:
        located = Finding(severity="major", kind="blocking", summary="wrong branch", file="src/a.py", line=3)

        self._assert_not_routed(located, failed=(0, 1))

    def test_is_not_routed_to_planning_when_a_behaviour_row_fails_too(self) -> None:
        self._assert_not_routed(Finding(severity="major", kind="blocking", summary=_ROWS_UNMET), failed=(0, 2))
