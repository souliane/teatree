"""A coding task out of rounds completes through the real recorder only once the forge holds its branch."""

from pathlib import Path

import pytest

from teatree.agents.runner_outcomes import MAX_ROUND_CONTINUATIONS, outcome_failure
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.models import Session, Task, Ticket
from tests._stranded_fixtures import BRANCH, Slot, git, held

_OUT_OF_ROUNDS = HarnessOutcome("lint is green again", None, None, tool_calls=4, round_handoff="round ceiling")


def _coding_task_past_its_rounds(slot: Slot, number: int) -> Task:
    ticket = held(slot, number, Ticket.State.PLAN_RECORDED)
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
    )
    for _ in range(MAX_ROUND_CONTINUATIONS):
        task.claim(claimed_by="test-worker", claimed_by_session="session-1")
        outcome_failure(task, _OUT_OF_ROUNDS, phase="coding")
    task.claim(claimed_by="test-worker", claimed_by_session="session-1")
    return task


class TestRoundCeilingHandOff:
    @pytest.mark.django_db
    def test_a_published_branch_completes_the_task_and_queues_testing(self, tmp_path: Path) -> None:
        slot = Slot.build(tmp_path)
        git("push", "-q", "origin", BRANCH, cwd=slot.path)
        task = _coding_task_past_its_rounds(slot, 1201)

        attempt = outcome_failure(task, _OUT_OF_ROUNDS, phase="coding")

        task.refresh_from_db()
        assert attempt is not None
        assert (attempt.error, task.status) == ("", Task.Status.COMPLETED)
        assert task.ticket.state == Ticket.State.CODED
        assert [queued.phase for queued in task.ticket.tasks.filter(status__in=Task.Status.active())] == ["testing"]

    @pytest.mark.django_db
    def test_a_branch_ahead_of_the_forge_keeps_the_failure(self, tmp_path: Path) -> None:
        task = _coding_task_past_its_rounds(Slot.build(tmp_path), 1202)

        attempt = outcome_failure(task, _OUT_OF_ROUNDS, phase="coding")

        task.refresh_from_db()
        assert attempt is not None
        assert attempt.error.startswith("round_ceiling_exhausted:")
        assert task.status == Task.Status.FAILED
