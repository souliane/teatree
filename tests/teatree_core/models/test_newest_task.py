"""The SQL reading of a ticket's newest task picks the task the Python reading picks."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Task, Ticket
from teatree.core.models.newest_task import newest_of, newest_of_its_ticket
from tests.factories import TaskFactory, TicketFactory


def _ticket_with_tasks(*created: object) -> Ticket:
    ticket = TicketFactory()
    for at in created:
        task = TaskFactory(ticket=ticket, status=Task.Status.COMPLETED)
        Task.objects.filter(pk=task.pk).update(created_at=at)
    return ticket


class TestTheNewestTaskReadsTheSameInSql(TestCase):
    def test_a_later_time_a_tie_and_a_missing_time(self) -> None:
        now = timezone.now()
        tickets = [
            _ticket_with_tasks(now - timedelta(hours=1), now, now - timedelta(hours=2)),
            _ticket_with_tasks(now, now),
            _ticket_with_tasks(None, now - timedelta(days=1), None),
            _ticket_with_tasks(None, None),
        ]

        in_sql = set(Task.objects.filter(newest_of_its_ticket(), ticket__in=tickets).values_list("pk", flat=True))

        in_python = {newest.pk for ticket in tickets if (newest := newest_of(Task.objects.filter(ticket=ticket)))}
        assert in_sql == in_python
        assert len(in_sql) == len(tickets)
