"""A resumed ticket follows the issue read for the dated wait that just ended."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import IssueOpenState
from teatree.started_tickets import ended_wait
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets_delivery import _active
from tests.teatree_started_tickets.test_started_tickets_ended_wait import _held_until_a_minute_ago, _issues


class TestEndedWaitEvidence(TestCase):
    def test_a_reopened_issue_is_read_again_after_another_wait_with_the_same_deadline(self) -> None:
        ticket = _held_until_a_minute_ago(2100)
        with _issues(the_factorys=False, state=IssueOpenState.CLOSED):
            sweep()
        ticket.refresh_from_db()
        deadline = ticket.wait_until()
        assert deadline is not None
        ticket.record_wait("recheck the reopened issue", until=deadline, set_by="example")
        with _issues(the_factorys=True):
            sweep()
        assert [task.phase for task in _active(ticket)] == ["planning"]

    def test_a_new_wait_does_not_inherit_the_previous_assignee(self) -> None:
        ticket = _held_until_a_minute_ago(2101)
        with _issues(the_factorys=False):
            sweep()
        ticket.refresh_from_db()
        ticket.record_wait("resume on reassignment", until=timezone.now(), set_by="example")
        with _issues(the_factorys=True):
            sweep()
        assert [task.phase for task in _active(ticket)] == ["planning"]

    def test_an_expired_closed_issue_read_is_checked_before_retiring_the_ticket(self) -> None:
        ticket = _held_until_a_minute_ago(2102)
        with _issues(the_factorys=False, state=IssueOpenState.CLOSED):
            sweep()
        ticket.refresh_from_db()
        ticket.merge_extra(
            merge_into_dicts={ended_wait.READ_KEY: {"at": (timezone.now() - dt.timedelta(days=1)).isoformat()}}
        )
        with _issues(the_factorys=True):
            sweep()
        assert [task.phase for task in _active(ticket)] == ["planning"]

    def test_an_invalid_issue_read_time_does_not_hold_an_assigned_ticket(self) -> None:
        for index, value in enumerate(
            (None, "2024-01-01T00:00:00", (timezone.now() + dt.timedelta(days=1)).isoformat())
        ):
            with self.subTest(value=value):
                ticket = _held_until_a_minute_ago(2110 + index)
                with _issues(the_factorys=False):
                    sweep()
                ticket.refresh_from_db()
                ticket.merge_extra(merge_into_dicts={ended_wait.READ_KEY: {"at": value}})
                with _issues(the_factorys=True):
                    sweep()
                assert [task.phase for task in _active(ticket)] == ["planning"]
