"""A planning task claimed on a loop's schedule row before the refusal existed completes into nothing."""

from django.test import TestCase

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import DeferredQuestion, PlanArtifact, Session, Task, Ticket
from teatree.core.models.transition import TicketTransition
from tests.factories import loop_schedule_row


def _complete_a_legacy_planning_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="planner")
    task = Task.objects.create(ticket=ticket, session=session, phase="planning")
    task.claim(claimed_by="test-worker")
    task.complete()
    return task


class TestAPlanningCompletionOnAScheduleRowAdvancesNothing(TestCase):
    def _assert_the_row_was_left_alone(self, anchor: Ticket, planning: Task) -> None:
        anchor.refresh_from_db()
        assert anchor.state == Ticket.State.NOT_STARTED
        assert not TicketTransition.objects.filter(ticket=anchor).exists()
        assert not Task.objects.filter(ticket=anchor).exclude(pk=planning.pk).exists()
        assert not DeferredQuestion.objects.exists()

    def test_a_row_with_no_plan_raises_no_wedge_question(self) -> None:
        for scheme in LoopAnchorScheme:
            anchor = loop_schedule_row(scheme)
            with self.subTest(scheme=scheme):
                self._assert_the_row_was_left_alone(anchor, _complete_a_legacy_planning_task(anchor))

    def test_a_row_carrying_a_legacy_plan_is_not_walked_to_plan_recorded(self) -> None:
        for scheme in LoopAnchorScheme:
            anchor = loop_schedule_row(scheme)
            PlanArtifact.objects.create(ticket=anchor, plan_text="legacy plan", recorded_by="planner")
            with self.subTest(scheme=scheme):
                self._assert_the_row_was_left_alone(anchor, _complete_a_legacy_planning_task(anchor))
