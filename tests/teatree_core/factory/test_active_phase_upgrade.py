from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from teatree.core.models import Session, Task
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.factories import TicketFactory


class TestActivePhaseUpgrade(TransactionTestCase):
    def test_upgrade_keeps_the_claim_and_separate_standing_requests(self) -> None:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket)
        standing = TicketFactory(
            issue_url=standing_conversation_anchor(overlay="test", phase="answering", requester="U1")
        )
        conversation = Session.objects.create(ticket=standing)
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            historical = executor.migrate([("core", "0015_ticket_wait_deadline")]).apps.get_model("core", "Task")
            holder = historical.objects.create(
                ticket_id=ticket.pk, session_id=session.pk, phase="review", status="claimed", claimed_by="worker"
            )
            duplicate = historical.objects.create(
                ticket_id=ticket.pk, session_id=session.pk, phase="reviewing", execution_reason="retain the task record"
            )
            requests = [
                historical.objects.create(ticket_id=standing.pk, session_id=conversation.pk, phase="answering")
                for _ in range(2)
            ]
        finally:
            MigrationExecutor(connection).migrate(latest)

        claim = Task.objects.get(pk=holder.pk)
        assert (claim.status, claim.claimed_by) == (Task.Status.CLAIMED, "worker")
        superseded = Task.objects.get(pk=duplicate.pk)
        assert (superseded.status, superseded.failure_kind) == (Task.Status.FAILED, "superseded")
        assert superseded.execution_reason == "retain the task record"
        assert (
            list(
                Task.objects.filter(pk__in=[request.pk for request in requests]).values_list(
                    "status", "owns_phase_slot"
                )
            )
            == [(Task.Status.PENDING, False)] * 2
        )
