import tempfile
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Session, Task, Ticket
from teatree.loop.shipping_hold_settle import settle_held_tickets
from tests._shipping_kit import Checkouts, row


class TestCoreSettlementKeepsTheExistingShippingTask(TestCase):
    def test_a_held_ticket_with_ahead_commits_reuses_its_pending_shipping_task(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        checkouts = Checkouts(base)
        path = checkouts.cut("1-ticket", "1-feature", ahead=True)
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.SELF_REVIEWED,
            extra={
                "shipping_hold": {
                    "reason": "awaiting verification",
                    "skipped": "no diff",
                    "held_at": timezone.now().isoformat(),
                    "checked_at": "",
                }
            },
        )
        row(ticket, path, "1-feature")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="shipping")

        settle_held_tickets()

        ticket.refresh_from_db()
        assert "shipping_hold" not in ticket.extra
        assert list(Task.objects.filter(ticket=ticket, phase="shipping").values_list("pk", flat=True)) == [task.pk]
