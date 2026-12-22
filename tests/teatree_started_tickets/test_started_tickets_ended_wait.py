"""After a wait a person dated, the issue decides the next step: an earlier stop neither retires nor starts a ticket."""

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import IssueOpenState
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.started_tickets import ended_wait, parks
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, Kind, classify
from tests.teatree_started_tickets.test_started_tickets_delivery import _active, _cancelled, _cards, _forge, _stopped

_STANDING_YES = "teatree.started_tickets.ended_wait.start_on_standing_yes"


def _held_until_a_minute_ago(number: int) -> Ticket:
    """A ticket a refresh stopped two days ago and a person then held until a date that has passed."""
    ticket = _stopped(_cancelled(number, source="system"))
    two_days_ago = timezone.now() - dt.timedelta(days=2)
    Task.objects.filter(ticket=ticket).update(created_at=two_days_ago)
    TaskAttempt.objects.filter(task__ticket=ticket).update(started_at=two_days_ago, ended_at=two_days_ago)
    ended = timezone.now() - dt.timedelta(minutes=1)
    ticket.record_wait("waits to be delivered inside one merge request per topic", until=ended, set_by="example")
    return ticket


@contextmanager
def _issues(*, the_factorys: bool, state: IssueOpenState = IssueOpenState.OPEN) -> Iterator[MagicMock]:
    with _forge(issue=state), patch(_STANDING_YES, return_value=the_factorys) as read:
        yield read


class TestADatedWaitThatEnded(TestCase):
    def test_a_stopped_row_whose_issue_is_open_and_the_factorys_gets_its_next_phase_and_is_not_retired(self) -> None:
        ticket = _held_until_a_minute_ago(2001)

        with _issues(the_factorys=True):
            sweep()
            sweep()

        ticket.refresh_from_db()
        assert ticket.state != Ticket.State.IGNORED
        assert [task.phase for task in _active(ticket)] == ["planning"]

    def test_control_the_same_stop_with_no_wait_still_retires_the_row(self) -> None:
        ticket = _stopped(_cancelled(2002, source="system"))

        with _issues(the_factorys=True):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_a_stop_given_after_the_wait_ended_retires_the_row_as_it_does_without_a_wait(self) -> None:
        ticket = _held_until_a_minute_ago(2003)
        TaskAttempt.objects.filter(task__ticket=ticket).update(ended_at=timezone.now())

        with _issues(the_factorys=True):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_rows_held_for_another_account_never_keep_a_row_not_yet_read_from_its_start(self) -> None:
        held = [_held_until_a_minute_ago(2040 + n) for n in range(ended_wait.STARTS_PER_PASS + 1)]
        with _issues(the_factorys=False):
            sweep()
            sweep()
        an_hour_ago = (timezone.now() - ended_wait.REREAD_AFTER).isoformat()
        for ticket in held:
            ticket.refresh_from_db()
            ticket.merge_extra(merge_into_dicts={ended_wait.READ_KEY: {"at": an_hour_ago}})
        unread = _held_until_a_minute_ago(2050)

        with _issues(the_factorys=True):
            sweep()

        assert [task.phase for task in _active(unread)] == ["planning"]
        assert all(
            ticket.state == Ticket.State.WORK_STARTED for ticket in Ticket.objects.filter(pk__in=[t.pk for t in held])
        )

    def test_many_waits_ending_together_start_no_more_tickets_per_pass_than_the_bound(self) -> None:
        tickets = [_held_until_a_minute_ago(2010 + n) for n in range(ended_wait.STARTS_PER_PASS + 2)]

        with _issues(the_factorys=True):
            sweep()
            after_one_pass = sum(bool(_active(ticket)) for ticket in tickets)
            sweep()

        assert after_one_pass == ended_wait.STARTS_PER_PASS
        assert all(_active(ticket) for ticket in tickets)

    def test_a_row_whose_issue_is_not_the_factorys_alone_is_neither_started_nor_retired_and_is_read_hourly(
        self,
    ) -> None:
        ticket = _held_until_a_minute_ago(2020)

        with _issues(the_factorys=False) as read:
            sweep()
            [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        ticket.refresh_from_db()
        assert (ticket.state, _active(ticket)) == (Ticket.State.WORK_STARTED, [])
        assert ended_wait.NOT_THE_FACTORYS in outcome.reason
        assert read.call_count == 1

    def test_a_row_whose_issue_closed_meanwhile_is_left_to_the_usual_rules(self) -> None:
        ticket = _held_until_a_minute_ago(2021)

        with _issues(the_factorys=True, state=IssueOpenState.CLOSED) as read:
            sweep()
            sweep()

        ticket.refresh_from_db()
        assert (ticket.state, read.call_count) == (Ticket.State.IGNORED, 0)

    def test_a_halted_row_stays_halted_and_its_issue_is_not_read(self) -> None:
        ticket = _held_until_a_minute_ago(2030)
        failure = {"retries": 0, "debugging": 0, "failure": "gate refusal: the command was denied by the gate"}
        ticket.merge_extra(set_keys={parks.RECOVERY_KEY: {"gate": failure}})

        with _issues(the_factorys=True) as read:
            verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert (verdict.kind, verdict.wait_ended, read.call_count) == (Kind.HALTED, False, 0)

    def test_a_row_waiting_on_a_persons_answer_keeps_waiting_and_is_not_started(self) -> None:
        ticket = _cancelled(2031)
        with _issues(the_factorys=True):
            sweep()
        [card] = _cards(ticket)
        two_days_ago = timezone.now() - dt.timedelta(days=2)
        Task.objects.filter(ticket=ticket).update(created_at=two_days_ago)
        TaskAttempt.objects.filter(task__ticket=ticket).update(started_at=two_days_ago, ended_at=two_days_ago)
        ended = timezone.now() - dt.timedelta(minutes=1)
        ticket.record_wait("waits for its topic", until=ended, set_by="example")

        with _issues(the_factorys=True) as read:
            sweep()

        card.refresh_from_db()
        assert (card.answered_at, _active(ticket), read.call_count) == (None, [], 0)
