"""A planner that returns a plan for a loop's schedule row fails its attempt: no plan is recorded on a row."""

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import PlanArtifact, Session, Task, Ticket
from tests.factories import TEST_ADEQUACY, loop_schedule_row


class TestAPlanReturnedForAScheduleRowFailsTheAttempt(TestCase):
    def test_the_attempt_fails_with_the_cadence_anchor_refusal_and_records_no_plan(self) -> None:
        anchor = loop_schedule_row(LoopAnchorScheme.SCANNING_NEWS)
        task = Task.objects.create(
            ticket=anchor, session=Session.objects.create(ticket=anchor, agent_id="planner"), phase="planning"
        )
        task.claim(claimed_by="loop-slot")

        attempt = record_result_envelope(
            task, {"plan_text": "the plan", "base_sha": "a" * 40, "adequacy": TEST_ADEQUACY}, phase="planning"
        )

        task.refresh_from_db()
        anchor.refresh_from_db()
        assert attempt.error.startswith("cadence_anchor: ")
        assert (task.status, anchor.state) == (Task.Status.FAILED, Ticket.State.NOT_STARTED)
        assert not PlanArtifact.objects.filter(ticket=anchor).exists()
