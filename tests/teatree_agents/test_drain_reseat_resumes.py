"""A run a deploy drain parked resumes its own conversation while its model's window has room."""

import pytest

from teatree.agents.attempt_recorder import AttemptUsage
from teatree.agents.runner_interruption import _record_checkpoint
from teatree.agents.session_lineage import resume_session_id
from teatree.core.models import IssuedSession, Session, Task, Ticket

SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
WINDOW = 1_000_000


def _drain_parked(context_tokens: int) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    task.claim(claimed_by="loop-slot")
    IssuedSession.objects.create(session_id=SESSION, task=task)
    usage = AttemptUsage(
        agent_session_id=SESSION,
        selected_harness="claude_sdk",
        context_tokens=context_tokens,
        context_window_tokens=WINDOW,
    )
    _record_checkpoint(task, checkpoint="checkpoint: this worker is quiescing for a rolling deploy", usage=usage)
    task.refresh_from_db()
    return task


@pytest.mark.django_db
class TestADrainReSeat:
    def test_resumes_the_parked_session(self) -> None:
        task = _drain_parked(WINDOW - 1)

        assert task.status == Task.Status.PENDING
        assert task.session_continuation == Task.SessionContinuation.SELF
        assert resume_session_id(task, harness="claude_sdk") == SESSION

    def test_starts_cold_only_once_its_window_is_full(self) -> None:
        task = _drain_parked(WINDOW)

        assert task.session_continuation == Task.SessionContinuation.FRESH
        assert resume_session_id(task, harness="claude_sdk") == ""
