"""A self-review HOLD blocked only on the plan is answered by a planning pass, not a coding rework."""

from django.test import TestCase

from teatree.core.models import Task
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_phase_disposition import queue_self_review_rework
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review

PLANNING_FINDING: dict[str, object] = {
    "severity": "major",
    "summary": "Rubric rows #8, #9 grade the plan, not the code",
    "kind": "blocking",
    "basis": "planning",
}
CODE_FINDING: dict[str, object] = {
    "severity": "major",
    "summary": "the branch never re-reads the ticket",
    "file": "x.py",
}


class TestAPlanningHoldQueuesNoCodingRework(TestCase):
    def test_a_hold_blocked_only_on_the_plan_mints_no_coding_task(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold", findings=[PLANNING_FINDING])
        review = SelfReview.open_hold_for(ticket)
        assert review is not None

        queue_self_review_rework(ticket, review)

        assert review.is_planning_hold
        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()

    def test_a_code_finding_beside_the_plan_finding_still_mints_one_rework(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold", findings=[PLANNING_FINDING, CODE_FINDING])
        review = SelfReview.open_hold_for(ticket)
        assert review is not None

        queue_self_review_rework(ticket, review)

        assert not review.is_planning_hold
        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 1
