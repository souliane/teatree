"""The health rows that count open tasks breaking the relevance rule; they must read 0."""

from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.operational_health import collect_signals
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests._db_failure import database_failure
from tests.factories import TicketFactory
from tests.teatree_core.factory._active_phase_fixture import allow_legacy_active_duplicates


def _relevance_summaries() -> list[str]:
    return sorted(signal.summary for signal in collect_signals().signals if signal.kind == "task_relevance")


def _insert(ticket: Ticket, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    # A bulk insert sends no save signal, so the row stands as one written before admission retired such tasks.
    return Task.objects.bulk_create([Task(ticket=ticket, session=session, phase=phase)])[0]


class TaskRelevanceHealthTests(TestCase):
    def test_a_pending_testing_task_on_a_merged_ticket_is_counted(self) -> None:
        _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.MERGED), "testing")

        assert _relevance_summaries() == ["open tasks failing the relevance rule: 1"]

    def test_two_open_tasks_in_one_phase_count_the_ticket_once(self) -> None:
        allow_legacy_active_duplicates()
        ticket = TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        _insert(ticket, "review")
        _insert(ticket, "reviewing")

        assert _relevance_summaries() == [
            "open tasks failing the relevance rule: 1",
            "tickets with more than one open task in a phase: 1",
        ]

    def test_a_task_retired_as_superseded_after_its_run_started_is_counted(self) -> None:
        ran = _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED), "testing")
        never_ran = _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED), "testing")
        Task.objects.filter(pk__in=[ran.pk, never_ran.pk]).update(
            status=Task.Status.FAILED, failure_kind=FailureKind.SUPERSEDED
        )
        TaskAttempt.objects.create(task=ran, ended_at=timezone.now(), exit_code=0, cost_usd=1.0)

        assert _relevance_summaries() == ["tasks retired as superseded after a run started: 1"]

    def test_no_signal_when_every_open_task_is_relevant(self) -> None:
        _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED), "testing")
        done = _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.MERGED), "testing")
        Task.objects.filter(pk=done.pk).update(status=Task.Status.COMPLETED)

        assert _relevance_summaries() == []

    def test_a_failed_read_is_unread_and_emits_no_signal(self) -> None:
        _insert(TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.MERGED), "testing")

        with patch(
            "teatree.core.factory.task_relevance_health.irrelevant_open_tasks",
            side_effect=database_failure(),
        ):
            collected = collect_signals()

        assert "task_relevance_signals" in collected.unread
        assert not [signal for signal in collected.signals if signal.kind == "task_relevance"]
