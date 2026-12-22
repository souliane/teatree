"""A run stores its harness session as soon as it has one, so a crash mid-run is resumed rather than restarted."""

from django.test import TestCase

from teatree.agents.session_lineage import resume_session_id
from teatree.agents.session_pointer import store_session_pointer
from teatree.core.models import IssuedSession, Session, Task
from tests.factories import planned_ticket

SDK_SESSION = "0b9d4f2a-6c1e-4a7b-9f3d-2e8c5a1b7d64"


def _running() -> Task:
    ticket = planned_ticket()
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    task = Task.objects.create(ticket=ticket, session=session, phase="coding")
    Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
    task.refresh_from_db()
    return task


class TestASessionStoredMidRun(TestCase):
    def test_a_run_that_died_before_any_attempt_was_recorded_is_continued_from_its_stored_session(self) -> None:
        task = _running()
        IssuedSession.objects.create(session_id=SDK_SESSION, task=task)

        assert store_session_pointer(task, SDK_SESSION) is True
        task.refresh_from_db()

        assert task.continuation_on_requeue() == Task.SessionContinuation.SELF
        Task.objects.filter(pk=task.pk).update(session_continuation=task.continuation_on_requeue())
        task.refresh_from_db()
        assert resume_session_id(task) == SDK_SESSION

    def test_a_session_row_another_task_shares_is_never_pointed_at_this_run(self) -> None:
        task = _running()
        Task.objects.create(ticket=task.ticket, session=task.session, phase="testing")

        assert store_session_pointer(task, SDK_SESSION) is False
        task.session.refresh_from_db()
        assert task.session.agent_id == "coding"

    def test_a_displaced_run_cannot_replace_the_new_claims_session_pointer(self) -> None:
        task = _running()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING)
        task.refresh_from_db()
        task.claim(claimed_by="worker-A")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.PENDING)
        successor = Task.objects.get(pk=task.pk)
        successor.claim(claimed_by="worker-B")
        assert store_session_pointer(successor, SDK_SESSION)

        assert not store_session_pointer(task, "0b9d4f2a-6c1e-4a7b-9f3d-2e8c5a1b7d65")
        task.session.refresh_from_db()
        assert task.session.agent_id == SDK_SESSION

    def test_a_pointer_that_is_not_a_server_session_id_is_not_stored(self) -> None:
        task = _running()

        assert store_session_pointer(task, "not-a-session") is False
        assert task.continuation_on_requeue() == Task.SessionContinuation.FRESH
