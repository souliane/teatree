"""Only factory work fills an intake slot: a wait on a person parks, and a ticket with no issue holds one."""

import datetime as dt
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.usage_window import record_park
from teatree.cli.doctor.checks_admission_pressure import _check_intake_budget_deadlock
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.intake.budget import read_intake_budget, release_deadlocked_holder
from teatree.core.modelkit.task_failure_taxonomy import OPERATOR_PAUSED_PREFIX
from teatree.core.models import ImplementedIssueMarker, Ticket, UnclaimedIntakeCandidate
from teatree.started_tickets.intake import assess, started_work_holds_intake
from teatree.started_tickets.waits import record_nothing_owed, renew_wait
from tests._intake_kit import (
    BILLINGAPI_ISSUE,
    ISSUE,
    OVERLAY,
    ago,
    ask_owner_about,
    busy,
    claimed,
    colleague_issue,
    factory_scanner,
    in_review,
    scan,
    scanner,
    started,
)

pytestmark = pytest.mark.usefixtures("factory_scene")

_LIMIT_TARGET = "teatree.core.intake.concurrency.resolve_intake_concurrency"


class TestAColleaguesIssueIsClaimedWhileTicketsWaitOnAPerson(TestCase):
    def test_forty_tickets_in_review_leave_the_slots_to_the_new_issue(self) -> None:
        for number in range(1, 41):
            in_review(number)
        issue = colleague_issue(61)

        signals = scan(scanner(issue, limit=2))

        assert [(signal.kind, signal.payload["url"]) for signal in signals] == [
            ("issue_intake.admitted", BILLINGAPI_ISSUE.format(61))
        ]
        assert ImplementedIssueMarker.objects.filter(overlay=OVERLAY, issue_url=BILLINGAPI_ISSUE.format(61)).exists()

    def test_two_busy_tickets_fill_the_slots_and_the_issue_is_recorded_as_waiting(self) -> None:
        busy(1)
        busy(2)
        issue = colleague_issue(61)

        signals = scan(scanner(issue, limit=2))

        assert signals == []
        assert list(UnclaimedIntakeCandidate.objects.values_list("issue_url", flat=True)) == [
            BILLINGAPI_ISSUE.format(61)
        ]


class TestAClaimOfATicketWaitingOnAPersonHoldsNoSlot(TestCase):
    def test_two_such_claims_leave_the_slots_to_a_new_issue_through_the_production_scanner(self) -> None:
        parked = [claimed(in_review(number)) for number in (1, 2)]

        signals = scan(factory_scanner(colleague_issue(61), limit=2))

        assert [(signal.kind, signal.payload["url"]) for signal in signals] == [
            ("issue_intake.admitted", BILLINGAPI_ISSUE.format(61))
        ]
        states = ImplementedIssueMarker.objects.filter(pk__in=[marker.pk for marker in parked]).values_list(
            "state", flat=True
        )
        assert set(states) == {ImplementedIssueMarker.State.TICKET_CREATED}

    def test_a_ticket_and_its_claim_are_one_wait_and_never_a_slot_as_well(self) -> None:
        claimed(in_review(1))
        claimed(busy(2))

        assessment = assess(OVERLAY, 1)

        assert assessment.holders == (ISSUE.format(2),)
        assert assessment.reason == (
            "1 started ticket(s) or claims hold the 1 intake slot(s); not counted: 1 waiting on a person"
        )

    def test_a_claim_is_matched_to_its_ticket_whatever_the_ticket_url_carries(self) -> None:
        ticket = in_review(1)
        Ticket.objects.filter(pk=ticket.pk).update(issue_url=f"{ISSUE.format(1)} fix")
        claimed(ticket, issue_url=ISSUE.format(1))

        assert assess(OVERLAY, 1).holders == ()
        assert read_intake_budget(OVERLAY, 1).holders == ()

    def test_a_claim_not_yet_linked_to_its_ticket_is_matched_by_the_issue_url(self) -> None:
        claimed(in_review(1), linked=False)

        assert assess(OVERLAY, 1).holders == ()
        assert read_intake_budget(OVERLAY, 1).holders == ()

    def test_a_claim_whose_ticket_has_nothing_queued_holds_no_slot_and_is_not_given_up(self) -> None:
        claimed(in_review(1))
        stuck = claimed(started(2))
        ImplementedIssueMarker.objects.filter(pk=stuck.pk).update(dispatched_at=ago(72))

        budget = read_intake_budget(OVERLAY, 1)

        assert budget.holders == ()
        assert release_deadlocked_holder(budget) is None
        stuck.refresh_from_db()
        assert stuck.state == ImplementedIssueMarker.State.TICKET_CREATED

    def test_a_held_ticket_keeps_its_claim_and_holds_no_seat_even_with_a_task_queued(self) -> None:
        held = busy(1)
        marker = claimed(held)
        ImplementedIssueMarker.objects.filter(pk=marker.pk).update(dispatched_at=ago(72))
        held.put_on_hold()
        held.save()

        budget = read_intake_budget(OVERLAY, 1)

        assert (assess(OVERLAY, 1).holders, budget.holders) == ((), ())
        assert release_deadlocked_holder(budget) is None
        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.TICKET_CREATED

    def test_the_budget_reading_holds_the_busy_claim_alone(self) -> None:
        claimed(in_review(1))
        claimed(busy(2))

        budget = read_intake_budget(OVERLAY, 2)

        assert [slot.issue_url for slot in budget.holders] == [ISSUE.format(2)]
        assert not budget.at_budget


class TestTheClaimBudgetAndTheIntakeHoldCountTheSameSeats(TestCase):
    def test_after_each_kind_of_holder_both_name_the_same_seats(self) -> None:
        holders = (
            ("a claimed busy ticket", lambda: claimed(busy(1))),
            ("a claim whose ticket waits on a person", lambda: claimed(in_review(2))),
            ("a started ticket nobody claimed", lambda: started(3)),
            ("a claimed ticket with nothing queued", lambda: claimed(started(5))),
            ("a started ticket with no issue", lambda: started(None)),
            ("a busy ticket with no issue", lambda: busy(None)),
            ("a busy ticket nobody claimed", lambda: busy(4)),
        )
        for case, add in holders:
            add()
            with self.subTest(after=case):
                held = assess(OVERLAY, 10).holders
                budget = read_intake_budget(OVERLAY, 10)

                assert sorted(slot.issue_url for slot in budget.holders) == sorted(held)
                assert budget.in_flight == len(held)
                assert sorted(slot.issue_url for slot in read_intake_budget("", 10).holders) == sorted(
                    assess("", 10).holders
                )

    def test_a_busy_ticket_with_no_issue_fills_a_seat_no_claim_backs(self) -> None:
        no_issue = busy(None)

        budget = read_intake_budget(OVERLAY, 1)

        assert [(slot.issue_url, slot.claimed) for slot in budget.holders] == [(f"ticket {no_issue.pk}", False)]
        assert budget.at_budget
        assert not budget.deadlocked


class TestATicketNothingIsMovingNeverJamsTheBudget(TestCase):
    def test_the_doctor_passes_with_only_an_idle_ticket_no_claim_backs(self) -> None:
        started(None, idle_hours=72)

        with patch(_LIMIT_TARGET, return_value=1):
            assert _check_intake_budget_deadlock() is True
        assert read_intake_budget(OVERLAY, 1).holders == ()

    def test_a_ticket_with_work_in_flight_does_not_jam_the_budget(self) -> None:
        busy(None)

        with patch(_LIMIT_TARGET, return_value=1):
            assert _check_intake_budget_deadlock() is True


class TestWhatFillsAnIntakeSlot(TestCase):
    def test_a_ticket_with_no_task_and_no_open_merge_request_fills_none_and_stays_counted(self) -> None:
        busy(1)
        cases = (
            ("started and never had a task", Ticket.State.WORK_STARTED),
            ("coded with its push refused", Ticket.State.CODED),
            ("tested and parked after a push recovery", Ticket.State.TESTED),
            ("pr opened with no live pr recorded", Ticket.State.PR_OPENED),
        )
        for number, (case, state) in enumerate(cases, start=300):
            claimed(started(number, state=state))
            with self.subTest(case=case):
                assessment = assess(OVERLAY, 1)

                assert assessment.holders == (ISSUE.format(1),)
                assert assessment.unmoved == number - 299
                assert "move on before new intake" in assessment.reason
                assert [slot.issue_url for slot in read_intake_budget(OVERLAY, 1).holders] == [ISSUE.format(1)]

    def test_the_same_ticket_fills_a_slot_again_once_its_next_task_is_queued(self) -> None:
        ticket = started(358)
        assert assess(OVERLAY, 1).holders == ()

        ticket.schedule_planning()

        assert assess(OVERLAY, 1).holders == (ISSUE.format(358),)

    def test_an_issue_whose_ticket_was_left_out_of_the_count_is_not_claimed_a_second_time(self) -> None:
        held = started(61)
        Ticket.objects.filter(pk=held.pk).update(issue_url=BILLINGAPI_ISSUE.format(61))

        signals = scan(scanner(colleague_issue(61), limit=1))

        assert signals == []
        assert Ticket.objects.count() == 1

    def test_an_owner_question_on_a_self_reviewed_ticket_fills_none(self) -> None:
        ticket = started(2, state=Ticket.State.SELF_REVIEWED)
        ask_owner_about(ticket)

        assert started_work_holds_intake(OVERLAY, 1) == ""

    def test_tickets_with_no_issue_each_fill_a_seat(self) -> None:
        busy(None)
        busy(None)

        assert started_work_holds_intake(OVERLAY, 3) == ""
        assert started_work_holds_intake(OVERLAY, 2).startswith("2 started ticket(s) or claims hold the 2")

    def test_the_reason_counts_what_it_did_not_count(self) -> None:
        busy(1)
        in_review(2)
        in_review(3)
        record_nothing_owed(started(None, idle_hours=48), "planning", until=timezone.now() + dt.timedelta(hours=2))

        reason = started_work_holds_intake(OVERLAY, 1)

        assert reason == (
            "1 started ticket(s) or claims hold the 1 intake slot(s); "
            "not counted: 2 waiting on a person, 1 with no task queued and no open merge request"
        )

    def test_an_idle_ticket_holds_even_an_uncapped_intake(self) -> None:
        idle = started(4, idle_hours=48)

        assert "move on before new intake" in started_work_holds_intake(OVERLAY, 0)
        assert assess(OVERLAY, 0).moves_on_first == (idle.issue_url,)

    def test_a_busy_ticket_alone_holds_no_slot_at_an_uncapped_limit(self) -> None:
        busy(5)

        assert started_work_holds_intake(OVERLAY, 0) == ""


def _operator_paused(ticket: Ticket) -> Ticket:
    task = ticket.tasks.get()
    task.claim(claimed_by="worker-A", lease_seconds=900)
    record_park(
        task,
        reason=f"{OPERATOR_PAUSED_PREFIX}paused by the operator",
        not_before=timezone.now() + dt.timedelta(days=3650),
    )
    return ticket


class TestWorkThatCannotMoveFillsNoSlot(TestCase):
    def test_a_ticket_whose_only_task_an_operator_paused_fills_no_slot(self) -> None:
        _operator_paused(busy(1))
        busy(2)

        assert assess(OVERLAY, 3).holders == (ISSUE.format(2),)

    def test_the_same_ticket_with_a_task_that_can_run_fills_a_slot(self) -> None:
        busy(1)
        busy(2)

        assert assess(OVERLAY, 3).holders == (ISSUE.format(1), ISSUE.format(2))

    def test_a_loop_anchor_row_fills_no_slot(self) -> None:
        Ticket.objects.create(
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            overlay=OVERLAY,
            issue_url=LoopAnchorScheme.TRIAGE_ASSESSOR.url(OVERLAY),
        )
        busy(2)

        assert assess(OVERLAY, 3).holders == (ISSUE.format(2),)


class TestStartedWorkMovesOnBeforeNewIntake(TestCase):
    def test_each_renewal_is_reported_but_holds_intake_only_after_expiry(self) -> None:
        ticket = started(9, idle_hours=48)
        start = timezone.now()
        for hour in range(3):
            now = start + dt.timedelta(hours=hour)
            with patch.object(timezone, "now", return_value=now):
                renew_wait(ticket, "recheck the issue", until=now + dt.timedelta(hours=1))
                assessment = assess(OVERLAY, 1)
                assert assessment.unexplained == int(hour > 0)
                assert not assessment.holds
        with patch.object(timezone, "now", return_value=start + dt.timedelta(hours=3)):
            assert assess(OVERLAY, 1).holds

    def test_no_issue_is_claimed_while_a_started_ticket_has_no_task_and_no_question(self) -> None:
        idle = started(5)

        signals = scan(scanner(colleague_issue(61), limit=3))

        assert signals == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=BILLINGAPI_ISSUE.format(61)).exists()
        assert assess(OVERLAY, 3).moves_on_first == (idle.issue_url,)
        assert "move on before new intake" in started_work_holds_intake(OVERLAY, 3)

    def test_the_same_ticket_with_its_next_task_queued_lets_the_issue_in(self) -> None:
        started(5).schedule_planning()

        signals = scan(scanner(colleague_issue(61), limit=3))

        assert [signal.payload["url"] for signal in signals] == [BILLINGAPI_ISSUE.format(61)]


class TestAProcessStatusLabelDoesNotDecideAdmission(TestCase):
    def test_an_issue_in_qa_review_assigned_to_the_factory_alone_is_admitted(self) -> None:
        issue = {**colleague_issue(61), "labels": ["Status::on hold"]}

        signals = scan(scanner(issue, limit=2))

        assert [(signal.kind, signal.payload["url"]) for signal in signals] == [
            ("issue_intake.admitted", BILLINGAPI_ISSUE.format(61))
        ]

    def test_the_same_issue_assigned_to_nobody_is_not(self) -> None:
        issue = {**colleague_issue(61), "labels": ["Status::on hold"], "assignees": []}

        assert scan(scanner(issue, limit=2)) == []
        assert not ImplementedIssueMarker.objects.filter(issue_url=BILLINGAPI_ISSUE.format(61)).exists()
