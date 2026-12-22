"""The task admission seat predicates partition live work by phase cost."""

from datetime import timedelta
from decimal import Decimal
from functools import partial
from unittest.mock import Mock, patch

import pytest
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from teatree.agents.runner_route_recording import park_after_route_failure
from teatree.agents.usage_window import record_park
from teatree.config.phase_names import phase_spellings
from teatree.core import managers_admission
from teatree.core.agent_admission import headless_admission_status
from teatree.core.cycle_time.timeline import engagements_for_tickets
from teatree.core.managers_admission import (
    ADMITTED_INFLIGHT_WINDOW,
    LoopPlace,
    SeatedApart,
    _lane_occupancy_q,
    in_loop_lane,
    loop_lane_q,
    record_measured_admission,
)
from teatree.core.modelkit.phases import (
    ADMISSION_LANES,
    COORDINATING_PHASE,
    KNOWN_PHASES,
    CheapClass,
    PhaseCost,
    phase_cost,
)
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.signals import _auto_enqueue_task
from teatree.core.worktree.checkout_fence import park_task_checkout
from tests._admission_walk import tasks_saved_without_admission_walk


class TestAdmissionSeatPredicates(TestCase):
    def test_future_parked_pending_task_releases_its_seat(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        coding = Task.objects.create(ticket=ticket, session=session, phase="coding")
        reviewing = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        now = timezone.now()
        Task.objects.filter(pk__in=[coding.pk, reviewing.pk]).update(
            status=Task.Status.PENDING,
            admitted_at=now - timedelta(seconds=1),
            not_before=now + timedelta(minutes=30),
        )
        assert Task.objects.expensive_lane_occupancy() == 0
        assert Task.objects.lane_occupancy(PhaseCost.CHEAP) == 0

    def test_a_park_due_now_keeps_its_throttle_seat(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now() - timedelta(seconds=1))
        task.refresh_from_db()

        task.park(not_before=timezone.now())

        assert Task.objects.get(pk=task.pk).not_before is not None
        assert Task.objects.expensive_lane_occupancy() == 1

    def test_future_park_stays_unseated_when_its_retry_becomes_due(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now())
        task.refresh_from_db()

        park_task_checkout(task, reason="checkout refused")
        task.refresh_from_db()
        assert task.admitted_at is None
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))

        assert Task.objects.expensive_lane_occupancy() == 0
        assert Task.objects.waiting_for_admission().filter(pk=task.pk).exists()

    def test_billed_usage_park_keeps_admission_history_for_cycle_time(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        admitted_at = timezone.now() - timedelta(minutes=2)
        Task.objects.filter(pk=task.pk).update(admitted_at=admitted_at)
        task.refresh_from_db()
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, cost_usd=Decimal("0.01"))

        record_park(task, reason="limit_parked: usage window", not_before=timezone.now() + timedelta(days=3))

        task.refresh_from_db()
        assert task.admitted_at == admitted_at
        assert len(engagements_for_tickets([ticket.pk])[ticket.pk, "coding"]) == 1
        assert Task.objects.expensive_lane_occupancy() == 0

    def test_short_route_failure_hold_keeps_readmit_throttle(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        admitted_at = timezone.now()
        Task.objects.filter(pk=task.pk).update(admitted_at=admitted_at)
        task.refresh_from_db()

        with patch("teatree.agents.runner_route_recording.learn_route_failure"):
            park_after_route_failure(task, Mock(), Mock(hold=timedelta(minutes=1)), phase="coding")

        task.refresh_from_db()
        assert task.admitted_at == admitted_at
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        assert not Task.objects.waiting_for_admission().filter(pk=task.pk).exists()

    def test_a_parked_seat_does_not_refuse_the_conditional_admission_stamp(self) -> None:
        parked, waiting = (
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
            for ticket in (Ticket.objects.create(), Ticket.objects.create())
        )
        now = timezone.now()
        Task.objects.filter(pk=parked.pk).update(
            status=Task.Status.PENDING, admitted_at=now, not_before=now + timedelta(minutes=30)
        )
        Task.objects.filter(pk=waiting.pk).update(status=Task.Status.PENDING, admitted_at=None)

        assert Task.objects.record_admission(waiting.pk, cheap_class=None, lane_ceiling=1)

    def test_a_row_held_into_the_future_is_refused_its_seat_and_a_due_row_takes_it(self) -> None:
        now = timezone.now()
        cases = (
            ("held for three hours", now + timedelta(hours=3), False),
            ("hold elapsed", now - timedelta(minutes=1), True),
            ("hold due this instant", now, True),
            ("never held", None, True),
        )
        for name, not_before, seats in cases:
            with self.subTest(name):
                ticket = Ticket.objects.create()
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
                Task.objects.filter(pk=task.pk).update(
                    status=Task.Status.PENDING, admitted_at=None, not_before=not_before
                )

                assert Task.objects.record_admission(task.pk, cheap_class=None) is seats

                task.refresh_from_db()
                assert (task.admitted_at is not None) is seats
                assert task.not_before == not_before

    def test_cost_lanes_exclude_expired_pending_seats(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        reviewing = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        coding = Task.objects.create(ticket=ticket, session=session, phase="coding")
        other = Ticket.objects.create()
        stale = Task.objects.create(ticket=other, session=Session.objects.create(ticket=other), phase="review")
        now = timezone.now()
        Task.objects.filter(pk=reviewing.pk).update(status=Task.Status.PENDING, admitted_at=now)
        Task.objects.filter(pk=coding.pk).update(status=Task.Status.PENDING, admitted_at=now)
        Task.objects.filter(pk=stale.pk).update(
            status=Task.Status.PENDING,
            admitted_at=now - ADMITTED_INFLIGHT_WINDOW - timedelta(seconds=1),
        )

        assert set(
            Task.objects.filter(_lane_occupancy_q(now, lane=CheapClass.REVIEW)).values_list("pk", flat=True)
        ) == {reviewing.pk}
        assert set(
            Task.objects.filter(_lane_occupancy_q(now, lane=PhaseCost.EXPENSIVE)).values_list("pk", flat=True)
        ) == {coding.pk}

    def test_future_park_is_not_reported_as_a_released_cheap_seat(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        Task.objects.filter(pk=task.pk).update(
            admitted_at=timezone.now() - ADMITTED_INFLIGHT_WINDOW - timedelta(seconds=1),
            not_before=timezone.now() + timedelta(minutes=30),
        )
        assert Task.objects.cheap_lane_seats_released() == 0

        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() - timedelta(seconds=1))
        assert Task.objects.cheap_lane_seats_released() == 1


class TestAdmissionLanesPartitionPhases(TestCase):
    def test_every_stored_phase_spelling_is_in_exactly_one_lane_matching_its_classification(self) -> None:
        spellings = {spelling for phase in KNOWN_PHASES for spelling in phase_spellings(phase)} | {"unregistered_phase"}
        with tasks_saved_without_admission_walk():
            for spelling in spellings:
                ticket = Ticket.objects.create()
                Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=spelling)

        for task in Task.objects.all():
            lanes = [lane for lane in ADMISSION_LANES if Task.objects.in_lane(lane).filter(pk=task.pk).exists()]
            assert lanes == [CheapClass.of(task.phase) or phase_cost(task.phase)], task.phase


class TestTheLoopLaneIsCountedByNoSeatBound(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _row(self, phase: str, *, role: str = Ticket.Role.AUTHOR, status: str = Task.Status.PENDING) -> Task:
        ticket = Ticket.objects.create(role=role)
        claimed = status == Task.Status.CLAIMED
        return Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase=phase,
            status=status,
            claimed_by="test" if claimed else "",
            lease_expires_at=timezone.now() + timedelta(hours=1) if claimed else None,
        )

    def test_membership_is_the_unattended_phases_and_a_review_of_any_merge_request(self) -> None:
        cases = (
            ("architectural_review", Ticket.Role.AUTHOR, True),
            ("backlog_sweep", Ticket.Role.AUTHOR, True),
            ("dogfood_smoke", Ticket.Role.AUTHOR, True),
            ("scanning_news", Ticket.Role.AUTHOR, True),
            ("docs_refresh", Ticket.Role.AUTHOR, True),
            ("triage_assessing", Ticket.Role.AUTHOR, True),
            ("escalation_composing", Ticket.Role.AUTHOR, True),
            ("reviewing", Ticket.Role.REVIEWER, True),
            ("review", Ticket.Role.REVIEWER, True),
            ("critic_reviewing", Ticket.Role.REVIEWER, True),
            ("reviewing", Ticket.Role.AUTHOR, False),
            ("shipping", Ticket.Role.REVIEWER, False),
            ("coding", Ticket.Role.REVIEWER, False),
            ("short_describe", Ticket.Role.AUTHOR, False),
        )
        for phase, role, member in cases:
            with self.subTest(phase=phase, role=role):
                row = self._row(phase, role=role)

                assert Task.objects.filter(loop_lane_q(), pk=row.pk).exists() is member
                assert in_loop_lane(row.phase, row.pk) is member

    def test_a_phase_alone_answers_for_a_periodic_row_and_never_for_a_review(self) -> None:
        assert in_loop_lane("docs_refresh")
        assert not in_loop_lane("reviewing")

    def test_staged_rows_seat_however_many_wait_and_each_loop_duty_seats_one(self) -> None:
        staged = [self._row("escalation_composing") for _ in range(4)]
        staged += [self._row("reviewing", role=Ticket.Role.REVIEWER) for _ in range(12)]
        duties = ("architectural_review", "backlog_sweep", "docs_refresh", "scanning_news")
        first = [self._row(phase) for phase in duties]
        second = [self._row(phase) for phase in duties]

        assert all(LoopPlace.book(Task.objects.all(), row.pk) for row in [*staged, *first])
        assert not any(LoopPlace.book(Task.objects.all(), row.pk) for row in second)

    def test_a_saved_ticket_wait_stops_shared_and_loop_bookings(self) -> None:
        rows = (self._row("coding"), self._row("reviewing", role=Ticket.Role.REVIEWER))
        bookings = (
            partial(record_measured_admission, ceiling=3),
            LoopPlace.book,
        )
        for row, book in zip(rows, bookings, strict=True):
            with self.subTest(phase=row.phase):
                until = timezone.now() + timedelta(hours=1)
                row.ticket.record_wait("awaiting a decision", until=until, set_by="example")

                assert not book(Task.objects.all(), row.pk)
                row.refresh_from_db()
                assert row.admitted_at is None

                assert row.ticket.release_wait(set_before=until)
                assert book(Task.objects.all(), row.pk)
                row.refresh_from_db()
                assert row.admitted_at is not None

    def test_a_row_outside_the_lane_cannot_take_a_loop_seat(self) -> None:
        assert not LoopPlace.book(Task.objects.all(), self._row("coding").pk)
        assert not LoopPlace.book(Task.objects.all(), self._row("reviewing").pk)

    def test_a_loop_row_cannot_take_a_shared_seat(self) -> None:
        assert not record_measured_admission(Task.objects.all(), self._row("architectural_review").pk, 8)

    def test_loop_seats_are_not_counted_against_the_shared_ceiling(self) -> None:
        self._row("coding", status=Task.Status.CLAIMED)
        for _ in range(9):
            self._row("architectural_review", status=Task.Status.CLAIMED)
        waiting = self._row("coding")

        assert record_measured_admission(Task.objects.all(), waiting.pk, 3)

    def test_the_shared_ceiling_still_counts_every_other_seat(self) -> None:
        for _ in range(3):
            self._row("coding", status=Task.Status.CLAIMED)
        waiting = self._row("coding")

        assert not record_measured_admission(Task.objects.all(), waiting.pk, 3)

    def test_the_occupancy_is_every_seated_and_running_loop_row_and_no_other(self) -> None:
        self._row("coding", status=Task.Status.CLAIMED)
        running = [self._row("reviewing", role=Ticket.Role.REVIEWER, status=Task.Status.CLAIMED) for _ in range(5)]
        seated = self._row("backlog_sweep")
        assert LoopPlace.book(Task.objects.all(), seated.pk)
        self._row("docs_refresh")

        assert SeatedApart.occupancy(timezone.now()).loop == len(running) + 1


class TestASeatedCoordinatingRowAndTheSharedRunCount(TestCase):
    """What the owner's running conversation occupies of the shared run count, at the booking and in the probe."""

    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.enterContext(patch.object(managers_admission._MEASURED_ADMISSION, "read", lambda: (False, 8)))
        ticket = Ticket.objects.create()
        Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase=COORDINATING_PHASE,
            status=Task.Status.CLAIMED,
            claimed_by="test",
            lease_expires_at=timezone.now() + timedelta(hours=1),
        )

    def test_an_ordinary_row_still_books_the_only_shared_run(self) -> None:
        ticket = Ticket.objects.create()
        waiting = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

        assert record_measured_admission(Task.objects.all(), waiting.pk, 1) is True

    def test_the_probe_counts_it_on_its_own_seat_and_no_shared_run(self) -> None:
        occupied = headless_admission_status().occupied

        assert (occupied.coordinating, occupied.shared) == (1, 0)


class TestARecordedMeasureNeedsItsRegistration(TestCase):
    def test_a_booking_refuses_to_run_before_the_core_app_registered_the_measures(self) -> None:
        with patch.object(managers_admission._MEASURED_ADMISSION, "read", None), pytest.raises(RuntimeError):
            record_measured_admission(Task.objects.all(), 1, ceiling=1)

    def test_the_booking_reads_the_measures_the_core_app_registered(self) -> None:
        with patch.object(managers_admission._MEASURED_ADMISSION, "read", lambda: (True, 0)):
            assert record_measured_admission(Task.objects.all(), 1, 0) is False
