"""A review in an agent slot gets the recorded plan in its brief, and a test it cannot run is a limit, not a stop."""

from django.test import TestCase

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import PlanArtifact, Session, Task
from tests.factories import planned_ticket

_PLAN = "Measurement: every attempt was refused (control DB, worker 5)."
_OLD_STOP = 'If CI, tests, or the plan cannot be read here, return "review_venue_limit":'


def _reviewing_brief(*, plan_text: str | None = _PLAN) -> str:
    ticket = planned_ticket()
    PlanArtifact.objects.filter(ticket=ticket).delete()
    if plan_text is not None:
        PlanArtifact.objects.create(ticket=ticket, plan_text=plan_text)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
    return "\n".join(phase_specific_lines(task, []))


class TestASlotReviewBrief(TestCase):
    def test_it_carries_the_recorded_plan_text(self) -> None:
        brief = _reviewing_brief()

        assert "RECORDED PLAN" in brief
        assert _PLAN in brief

    def test_it_says_so_when_no_plan_is_recorded(self) -> None:
        assert "no plan artifact is recorded for the work ticket" in _reviewing_brief(plan_text=None)

    def test_a_test_it_cannot_run_is_a_named_limit_and_the_verdict_still_comes_from_the_diff(self) -> None:
        brief = _reviewing_brief()

        assert _OLD_STOP not in brief
        assert "TESTS THIS SLOT CANNOT RUN" in brief
        assert '"basis": "venue_limit"' in brief
        assert "Return review_venue_limit only when the diff itself cannot be read" in brief

    def test_a_long_plan_is_cut_with_a_pointer(self) -> None:
        brief = _reviewing_brief(plan_text="step\n" * 5000)

        assert "plan truncated" in brief
        assert len(brief.encode()) < 40_000
