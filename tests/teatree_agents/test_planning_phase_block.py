"""The planner is told the standing live-measurement criterion and how to meet it while it plans."""

from django.test import TestCase

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.rubric_phase_criteria import LIVE_MEASUREMENT


def _planning_task() -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    session = Session.objects.create(ticket=ticket, agent_id="planning")
    return Task.objects.create(ticket=ticket, session=session, phase="planning")


class TestThePlanningBriefNamesTheLiveMeasurement(TestCase):
    def test_the_brief_carries_the_criterion_its_exemption_and_the_way_to_meet_it(self) -> None:
        brief = "\n".join(phase_specific_lines(_planning_task(), []))

        assert LIVE_MEASUREMENT in brief
        assert "does not apply to a change whose pull request touches only test files" in brief
        assert "take it now, while you plan" in brief
