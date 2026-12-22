from django.test import TestCase

from teatree.core.models import DeferredQuestion, Session, Task, Ticket


def _scoping_task(state: str, *, status: str) -> tuple[Ticket, Task]:
    ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=state)
    session = Session.objects.create(ticket=ticket, agent_id="scoping")
    return ticket, Task.objects.create(ticket=ticket, session=session, phase="scoping", status=status)


class TestScopingCompletionWalksAnUnscopedTicket(TestCase):
    def test_completing_a_scoping_task_walks_a_not_started_ticket_to_work_started(self) -> None:
        ticket, task = _scoping_task(Ticket.State.NOT_STARTED, status=Task.Status.PENDING)
        task.claim(claimed_by="test")

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not DeferredQuestion.pending().exists()
        assert list(ticket.transitions.order_by("pk").values_list("from_state", "to_state")) == [
            (Ticket.State.NOT_STARTED, Ticket.State.SCOPED),
            (Ticket.State.SCOPED, Ticket.State.WORK_STARTED),
        ]

    def test_replaying_a_completed_scoping_task_on_a_not_started_ticket_walks_it_once(self) -> None:
        ticket, _ = _scoping_task(Ticket.State.NOT_STARTED, status=Task.Status.COMPLETED)

        first = Task.objects.filter(ticket=ticket).replay_orphaned_transitions()
        tasks_after_first = Task.objects.count()
        second = Task.objects.filter(ticket=ticket).replay_orphaned_transitions()

        ticket.refresh_from_db()
        assert (first, second) == (1, 0)
        assert ticket.state == Ticket.State.WORK_STARTED
        assert Task.objects.count() == tasks_after_first
        assert not DeferredQuestion.pending().exists()

    def test_completing_a_scoping_task_on_a_work_started_ticket_changes_nothing(self) -> None:
        ticket, task = _scoping_task(Ticket.State.WORK_STARTED, status=Task.Status.PENDING)
        task.claim(claimed_by="test")

        task.complete()

        ticket.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not ticket.transitions.exists()
        assert not DeferredQuestion.objects.exists()

    def test_completing_a_scoping_task_on_a_scoped_ticket_still_reaches_work_started(self) -> None:
        ticket, task = _scoping_task(Ticket.State.SCOPED, status=Task.Status.PENDING)
        task.claim(claimed_by="test")

        task.complete()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not DeferredQuestion.pending().exists()
