"""The PR-state gate every reviewer mint passes through."""

from collections.abc import Callable
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.review_state import REVIEW_WINDOW_KEY
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.ticket_external_review import (
    ReviewDeclined,
    live_failed_tasks,
    reviewer_dispatch_decline,
    schedule_external_review,
)
from teatree.loop.mechanical import reviewer_task_orphaned
from teatree.loop.stuck_ticket_redispatch import _live_tickets_with_nothing_in_flight
from teatree.loop.transient_requeue import _non_terminal_failed_tasks
from teatree.started_tickets.verdict import started_tickets
from tests._pr_open_state_stub import pr_open_state
from tests._rearmed_review import (
    PUSHED_HEAD,
    delivered_review,
    fail_review,
    mint_review,
    refused_review_at_pushed_head,
    review_failed_after_a_push_during_its_run,
    review_failed_before_running,
)

_PR = "https://github.com/org/app/pull/7"
_UNKNOWN_STATE = "retired_state_zz"
_LOGGER = "teatree.core.models.ticket_external_review"


def _reviewer(**overrides: object) -> Ticket:
    fields: dict[str, object] = {"overlay": "acme", "issue_url": _PR, "role": Ticket.Role.REVIEWER}
    fields.update(overrides)
    return Ticket.objects.create(**fields)


class TestFinishedPrMintsNothing(TestCase):
    def test_a_merged_pr_mints_no_task_and_retires_the_ticket(self) -> None:
        ticket = _reviewer()

        with pr_open_state(PrOpenState.MERGED), self.assertLogs(_LOGGER, level="INFO") as logs:
            result = schedule_external_review(ticket)

        assert result is ReviewDeclined.RETIRED
        assert not Task.objects.filter(ticket=ticket).exists()
        assert not Session.objects.filter(ticket=ticket).exists()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert any("Retired reviewer ticket" in line for line in logs.output)

    def test_a_closed_pr_mints_no_task_and_retires_the_ticket(self) -> None:
        ticket = _reviewer()

        with pr_open_state(PrOpenState.CLOSED):
            result = schedule_external_review(ticket)

        assert result is ReviewDeclined.RETIRED
        assert not Task.objects.filter(ticket=ticket).exists()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    def test_a_settled_pr_on_a_ticket_that_cannot_be_ignored_is_not_reported_retired(self) -> None:
        ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED)

        with pr_open_state(PrOpenState.MERGED), self.assertLogs(_LOGGER, level="INFO") as logs:
            result = schedule_external_review(ticket)

        assert result is ReviewDeclined.NOTHING_OWED
        assert not Task.objects.filter(ticket=ticket).exists()
        assert not Session.objects.filter(ticket=ticket).exists()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert not any("Retired reviewer ticket" in line for line in logs.output)
        assert sum("Not retiring" in line for line in logs.output) == 1


class TestUnreadablePrStateFailsClosed(TestCase):
    def _assert_declined_untouched(self, ticket: Ticket, result: object) -> None:
        assert result is ReviewDeclined.PR_STATE_UNKNOWN
        assert not Task.objects.filter(ticket=ticket).exists()
        assert not Session.objects.filter(ticket=ticket).exists()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.NOT_STARTED

    def test_an_unknown_forge_state_mints_nothing(self) -> None:
        ticket = _reviewer()

        with pr_open_state(PrOpenState.UNKNOWN):
            result = schedule_external_review(ticket)

        self._assert_declined_untouched(ticket, result)

    def test_a_forge_read_that_raises_mints_nothing(self) -> None:
        ticket = _reviewer()

        with pr_open_state(raises=True):
            result = schedule_external_review(ticket)

        self._assert_declined_untouched(ticket, result)

    def test_no_code_host_for_the_pr_mints_nothing(self) -> None:
        ticket = _reviewer()

        with pr_open_state(no_host=True):
            result = schedule_external_review(ticket)

        self._assert_declined_untouched(ticket, result)


class TestUnreviewableStateSkipsTheForge(TestCase):
    def test_an_ignored_ticket_is_owed_nothing_and_the_forge_is_not_read(self) -> None:
        ticket = _reviewer(state=Ticket.State.IGNORED)

        with pr_open_state() as host:
            result = schedule_external_review(ticket)

        assert result is ReviewDeclined.NOTHING_OWED
        assert host.calls == []
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_an_unknown_state_is_owed_nothing_warns_and_the_forge_is_not_read(self) -> None:
        ticket = _reviewer()
        Ticket.objects.filter(pk=ticket.pk).update(state=_UNKNOWN_STATE)
        ticket.refresh_from_db()

        with pr_open_state() as host, self.assertLogs("teatree.core.models.ticket_external_review", "WARNING") as logs:
            result = schedule_external_review(ticket)

        assert result is ReviewDeclined.NOTHING_OWED
        assert host.calls == []
        assert any(_UNKNOWN_STATE in line for line in logs.output)
        assert not Task.objects.filter(ticket=ticket).exists()


class TestOpenPrStillGetsItsReview(TestCase):
    def test_an_open_pr_mints_the_reviewing_task(self) -> None:
        ticket = _reviewer()

        with pr_open_state(PrOpenState.OPEN) as host:
            result = schedule_external_review(ticket)

        assert isinstance(result, Task)
        assert result.phase == "reviewing"
        assert host.calls == [_PR]

    def test_an_in_flight_sibling_is_returned_without_a_forge_read(self) -> None:
        ticket = _reviewer()
        with pr_open_state():
            first = schedule_external_review(ticket)

        with pr_open_state(PrOpenState.MERGED) as host:
            second = schedule_external_review(ticket)

        assert isinstance(first, Task)
        assert second == first
        assert host.calls == []

    def test_the_minted_task_records_the_head_it_reviews(self) -> None:
        ticket = _reviewer(extra={"reviewed_sha": "a" * 40, "last_review_state": "approved"})

        with pr_open_state():
            result = schedule_external_review(ticket, head_sha="b" * 40)

        ticket.refresh_from_db()
        assert isinstance(result, Task)
        assert ticket.extra["reviewed_sha"] == "b" * 40
        assert "last_review_state" not in ticket.extra

    def test_a_mint_refused_after_the_head_was_aimed_leaves_it_unrecorded(self) -> None:
        ticket = _reviewer(extra={"reviewed_sha": "a" * 40})

        with pr_open_state(), patch("teatree.core.factory.phase_task_mint.wanted_refusal", return_value="not wanted"):
            result = schedule_external_review(ticket, head_sha="b" * 40)

        assert result is ReviewDeclined.NOTHING_OWED
        assert ticket.extra["reviewed_sha"] == "a" * 40
        ticket.refresh_from_db()
        assert ticket.extra["reviewed_sha"] == "a" * 40
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_the_decline_gate_admits_an_open_pr(self) -> None:
        with pr_open_state():
            assert reviewer_dispatch_decline(_reviewer()) is None


def test_sweep_admission_never_admits_a_state_the_review_cannot_advance() -> None:
    field = Ticket._meta.get_field("state")
    sources = {
        transition.source
        for transition in field.get_all_transitions(Ticket)
        if transition.name == "mark_reviewed_externally"
    }

    assert Ticket.pre_ship_states() | {Ticket.State.REVIEW_DELIVERED} <= sources


def _queries(read: Callable[[], object]) -> int:
    with CaptureQueriesContext(connection) as queries:
        read()
    return len(queries)


def _rerun(review: Task) -> bool:
    return [task.pk for task in live_failed_tasks(Task.objects.filter(pk=review.pk))] == [review.pk]


class TestAFailedReReviewIsRerunOnlyAtTheArmedHead(TestCase):
    def test_the_refused_run_at_the_pushed_head_is_rerun(self) -> None:
        assert _rerun(refused_review_at_pushed_head())

    def test_a_run_at_the_head_before_a_push_is_not_rerun(self) -> None:
        assert not _rerun(review_failed_after_a_push_during_its_run(pr_number=2))

    def test_a_malformed_review_window_on_one_ticket_leaves_the_sweep_reading_the_others(self) -> None:
        owed = refused_review_at_pushed_head()
        ticket, _ = delivered_review(pr_number=2)
        fail_review(mint_review(ticket, PUSHED_HEAD))
        ticket.merge_extra(set_keys={REVIEW_WINDOW_KEY: "not a number"})

        assert [task.pk for task in _non_terminal_failed_tasks()] == [owed.pk]


def _discharged(number: int) -> None:
    delivered_review(failures_before_delivery=2, pr_number=number)


def _orphaned_on_merge(number: int) -> None:
    ticket, _ = delivered_review(pr_number=number)
    review = mint_review(ticket, PUSHED_HEAD)
    reviewer_task_orphaned({"ticket_id": ticket.pk, "reason": "PR merged", "url": ticket.issue_url})
    review.refresh_from_db()
    assert review.status == Task.Status.COMPLETED


def _failed_before_running(number: int) -> None:
    review_failed_before_running(pr_number=number)


def _failed_at_an_older_head(number: int) -> None:
    review_failed_after_a_push_during_its_run(pr_number=number)


class TestADeliveredTicketIsLiveOnlyWhileItsNewestTaskIsAFailedReReview(TestCase):
    def test_the_stuck_sweeps_see_the_refused_and_the_raced_review_and_no_other_delivered_ticket(self) -> None:
        refused = refused_review_at_pushed_head(pr_number=1).ticket_id
        raced = review_failed_after_a_push_during_its_run(pr_number=2).ticket_id
        _discharged(3)
        _orphaned_on_merge(4)
        _failed_before_running(5)
        mint_review(refused_review_at_pushed_head(pr_number=6).ticket, PUSHED_HEAD)

        assert {ticket.pk for ticket in started_tickets()} == {refused, raced}
        assert {ticket.pk for ticket in _live_tickets_with_nothing_in_flight()} == {refused, raced}


class TestADeliveredTicketsHistoryCostsTheSweepsNothing(TestCase):
    def _assert_one_costs_what_eight_do(self, deliver: Callable[[int], None]) -> None:
        reads = (_non_terminal_failed_tasks, _live_tickets_with_nothing_in_flight, started_tickets)
        deliver(1)
        one = [_queries(read) for read in reads]
        for number in range(2, 9):
            deliver(number)

        assert [_queries(read) for read in reads] == one

    def test_a_discharged_review(self) -> None:
        self._assert_one_costs_what_eight_do(_discharged)

    def test_a_review_minted_at_the_pushed_head_and_closed_when_the_pr_merged(self) -> None:
        self._assert_one_costs_what_eight_do(_orphaned_on_merge)

    def test_a_review_at_the_pushed_head_that_failed_before_it_ran(self) -> None:
        self._assert_one_costs_what_eight_do(_failed_before_running)

    def test_a_review_that_ran_at_an_older_head_and_failed(self) -> None:
        self._assert_one_costs_what_eight_do(_failed_at_an_older_head)
