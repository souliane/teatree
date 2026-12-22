"""Integration test for ``PendingTasksScanner`` against the real Task model."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.models.external_delivery import mark_external_delivery
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.loop.scanners.pending_tasks import PendingTasksScanner
from tests.factories import PullRequestFactory


class PendingTasksScannerTests(TestCase):
    def _ticket(self, issue_url: str) -> Ticket:
        return Ticket.objects.create(issue_url=issue_url, overlay="acme")

    def _session(self, ticket: Ticket) -> Session:
        return Session.objects.create(ticket=ticket, agent_id="test-agent")

    def test_emits_signal_per_pending_task(self) -> None:
        ticket = self._ticket("https://example.com/issues/1")
        session = self._session(ticket)
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.PENDING)
        Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)
        signals = PendingTasksScanner().scan()
        assert len(signals) == 1
        assert signals[0].kind == "pending_task"
        assert signals[0].payload["phase"] == "reviewing"
        assert signals[0].payload["status"] == Task.Status.PENDING

    def test_respects_limit(self) -> None:
        for number in range(3):
            ticket = self._ticket(f"https://example.com/issues/{200 + number}")
            Task.objects.create(ticket=ticket, session=self._session(ticket), phase="coding")
        signals = PendingTasksScanner(limit=2).scan()
        assert len(signals) == 2

    def test_a_started_pull_request_takes_priority_when_its_park_expires(self) -> None:
        unstarted = self._ticket("https://example.com/issues/20")
        ready = Task.objects.create(ticket=unstarted, session=self._session(unstarted), phase="coding")
        started = self._ticket("https://example.com/issues/21")
        parked = Task.objects.create(
            ticket=started,
            session=self._session(started),
            phase="coding",
            not_before=timezone.now() + timedelta(days=1),
        )
        PullRequestFactory(ticket=started, state="open")

        scanner = PendingTasksScanner(limit=1)
        assert [signal.payload["task_id"] for signal in scanner.scan()] == [ready.pk]

        Task.objects.filter(pk=parked.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        assert [signal.payload["task_id"] for signal in scanner.scan()] == [parked.pk]

    def test_a_held_ticket_does_not_emit_work_or_hide_a_runnable_task(self) -> None:
        held = Ticket.objects.create(issue_url="https://example.com/issues/30", state=Ticket.State.ON_HOLD)
        Task.objects.create(ticket=held, session=self._session(held), phase="coding")
        PullRequestFactory(ticket=held, state="open")
        runnable = self._ticket("https://example.com/issues/31")
        task = Task.objects.create(ticket=runnable, session=self._session(runnable), phase="coding")

        assert [signal.payload["task_id"] for signal in PendingTasksScanner(limit=1).scan()] == [task.pk]

    def test_a_manual_delivery_holds_even_a_free_form_task_until_the_lease_ends(self) -> None:
        ticket = self._ticket("https://example.com/issues/32")
        task = Task.objects.create(ticket=ticket, session=self._session(ticket), phase="free_form")
        scanner = PendingTasksScanner()
        mark_external_delivery(ticket)
        assert scanner.scan() == []

        mark_external_delivery(ticket, lease_seconds=-1)
        assert [signal.payload["task_id"] for signal in scanner.scan()] == [task.pk]

    def test_summary_uses_human_subject_not_bare_phase(self) -> None:
        ticket = self._ticket("https://example.com/issues/3")
        session = self._session(ticket)
        Task.objects.create(
            ticket=ticket,
            session=session,
            phase="short_describe",
            subject="Provision smoke: t3-teatree",
            status=Task.Status.PENDING,
        )
        signals = PendingTasksScanner().scan()
        assert signals[0].payload["subject"] == "Provision smoke: t3-teatree"
        assert "(short_describe)" not in signals[0].summary
        assert "Provision smoke: t3-teatree" in signals[0].summary
