from django.test import TestCase

from teatree.core.factory.stuck_ticket_halt import record_ticket_halt, ticket_halt_is_current
from teatree.core.models import Session, Task, Ticket


class TestStuckTicketHalt(TestCase):
    def test_new_task_or_review_head_expires_the_halt(self) -> None:
        ticket = Ticket.objects.create(extra={"reviewed_sha": "first"})
        assert not ticket_halt_is_current(ticket)

        record_ticket_halt(ticket, reason="spent")
        assert ticket_halt_is_current(ticket)
        assert ticket.extra["stuck_halt"]["reason"] == "spent"

        session = Session.objects.create(ticket=ticket, agent_id="planning")
        Task.objects.create(ticket=ticket, session=session, phase="planning")
        assert not ticket_halt_is_current(ticket)

        record_ticket_halt(ticket, reason="still spent")
        assert ticket_halt_is_current(ticket)
        ticket.merge_extra(set_keys={"reviewed_sha": "second"})
        assert not ticket_halt_is_current(ticket)

    def test_a_ticket_that_moved_on_without_a_new_task_has_no_current_halt(self) -> None:
        ticket = Ticket.objects.create(state=Ticket.State.PLAN_RECORDED)
        record_ticket_halt(ticket, reason="the parts are merged and the ticket cannot move on")
        assert ticket_halt_is_current(ticket)

        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)
        ticket.refresh_from_db()

        assert not ticket_halt_is_current(ticket)
