"""The live repair of a blank-claim CLAIMED row: a manual claim gives it a lease the reclaim sweep then requeues."""

from datetime import timedelta

from django.core.management import call_command
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Session, Task, Ticket
from teatree.core.signals import _auto_enqueue_task


class TestABlankClaimRowIsRepairedThroughTheManualClaim(TestCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR)
        self.task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, overlay="test", agent_id="agent-1"),
            phase="coding",
            status=Task.Status.CLAIMED,
            claimed_generation="1a1a1a1a1a1a",
        )

    def test_the_claimed_row_gets_a_lease_and_the_sweep_requeues_it_once_the_lease_lapses(self) -> None:
        call_command("tasks", "claim", claimed_by="blank-claim-repair", task_id=self.task.pk)

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.CLAIMED
        assert self.task.claimed_by == "blank-claim-repair"
        assert self.task.lease_expires_at is not None
        assert Task.objects.reclaim_orphaned_claims() == 0

        Task.objects.filter(pk=self.task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        assert Task.objects.reclaim_orphaned_claims() == 1

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert self.task.claimed_by == ""
        assert self.task.ticket.state == Ticket.State.NOT_STARTED
