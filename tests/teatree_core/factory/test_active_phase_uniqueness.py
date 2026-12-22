import pytest
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase

from teatree.core.models import Session, Task
from tests.factories import TicketFactory


class TestActivePhaseExemption(TransactionTestCase):
    def test_bulk_insert_cannot_exempt_an_ordinary_active_root(self) -> None:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket)
        Task.objects.create(ticket=ticket, session=session, phase="coding")

        with pytest.raises(IntegrityError, match="task_phase_slot_identity"), transaction.atomic():
            Task.objects.bulk_create([Task(ticket=ticket, session=session, phase="code", owns_phase_slot=False)])


class TestActivePhaseUniqueness(TestCase):
    def test_bulk_insert_cannot_create_a_second_active_root_for_a_phase_alias(self) -> None:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket)
        Task.objects.create(ticket=ticket, session=session, phase="review", status=Task.Status.CLAIMED)

        with pytest.raises(IntegrityError, match="task_active_phase_unique"), transaction.atomic():
            Task.objects.bulk_create([Task(ticket=ticket, session=session, phase="reviewing")])

    def test_database_cannot_reopen_a_terminal_root_while_its_phase_is_active(self) -> None:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket)
        previous = Task.objects.create(ticket=ticket, session=session, phase="test", status=Task.Status.FAILED)
        Task.objects.create(ticket=ticket, session=session, phase="testing")

        with pytest.raises(IntegrityError, match="task_active_phase_unique"), transaction.atomic():
            Task.objects.filter(pk=previous.pk).update(status=Task.Status.PENDING)

    def test_failed_phase_can_retry_after_its_replacement_finishes(self) -> None:
        ticket = TicketFactory()
        session = Session.objects.create(ticket=ticket)
        failed = Task.objects.create(
            ticket=ticket, session=session, phase="test", status=Task.Status.FAILED, failure_reason="previous failure"
        )
        replacement = Task.objects.create(ticket=ticket, session=session, phase="testing")

        assert failed.reopen() is False
        failed.refresh_from_db()
        assert (failed.status, failed.failure_reason) == (Task.Status.FAILED, "previous failure")

        Task.objects.filter(pk=replacement.pk).update(status=Task.Status.COMPLETED)
        assert failed.reopen() is True
        assert (failed.status, failed.failure_reason) == (Task.Status.PENDING, "")
