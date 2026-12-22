"""A resumed CLI session reports its running total; an attempt records only what its own run spent."""

import pytest
from django.test import TestCase

from teatree.agents.runner import HarnessOutcome, _outcome_failure
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests.teatree_agents._sdk_fake import result_message

_SESSION = "095ed651-0420-426f-856f-724139ef2e67"
_OTHER_SESSION = "6bcafbba-6419-40f2-8ff2-99ff26a0138e"


def _checkpointed(session: str, reported_total: float) -> HarnessOutcome:
    return HarnessOutcome(
        agent_text="half-way through the change",
        result_message=result_message(
            session_id=session,
            subtype="error_during_execution",
            is_error=True,
            num_turns=24,
            total_cost_usd=reported_total,
            usage={"input_tokens": 38, "output_tokens": 12304},
        ),
        stuck_reason="checkpoint: this worker is quiescing for a rolling deploy",
        checkpointed=True,
    )


class TestAResumedAttemptRecordsOnlyItsOwnCost(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/430")
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.PENDING)

    def run_ending(self, session: str, reported_total: float) -> TaskAttempt:
        self.task.refresh_from_db()
        self.task.claim(claimed_by="worker-A", lease_seconds=900)
        attempt = _outcome_failure(self.task, _checkpointed(session, reported_total), phase="testing")
        assert attempt is not None
        attempt.refresh_from_db()
        return attempt

    def test_each_run_of_a_session_records_the_difference_its_result_adds_to_the_running_total(self) -> None:
        first = self.run_ending(_SESSION, 2.6266738)
        second = self.run_ending(_SESSION, 5.5188491)
        third = self.run_ending(_SESSION, 6.5188491)

        assert first.cost_usd == pytest.approx(2.6266738)
        assert second.cost_usd == pytest.approx(2.8921753)
        assert third.cost_usd == pytest.approx(1.0)
        assert sum(attempt.cost_usd for attempt in (first, second, third)) == pytest.approx(6.5188491)

    def test_a_row_recorded_before_the_difference_was_taken_counts_as_the_running_total_it_was(self) -> None:
        TaskAttempt.objects.create(task=self.task, exit_code=1, agent_session_id=_SESSION, cost_usd=2.0)
        TaskAttempt.objects.create(task=self.task, exit_code=1, agent_session_id=_SESSION, cost_usd=5.0)

        assert self.run_ending(_SESSION, 6.0).cost_usd == pytest.approx(1.0)

    def test_a_session_that_no_earlier_attempt_ran_in_records_its_reported_total(self) -> None:
        self.run_ending(_SESSION, 2.0)

        assert self.run_ending(_OTHER_SESSION, 3.5).cost_usd == pytest.approx(3.5)

    def test_a_total_below_the_one_already_recorded_is_the_runs_own_cost(self) -> None:
        self.run_ending(_SESSION, 4.0)

        assert self.run_ending(_SESSION, 1.5).cost_usd == pytest.approx(1.5)
