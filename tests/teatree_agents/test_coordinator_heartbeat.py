"""The resident coordinator's heartbeat is read from the task rows and the worker's live session list, with no table."""

from datetime import timedelta

import pytest
from django.utils import timezone

from teatree.agents.coordinator_heartbeat import FRESH_WITHIN, read_heartbeat
from teatree.core.models import SessionCommand, Task
from tests.factories import SessionFactory, TicketFactory

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

OVERLAY = "t3-teatree"


def _coordinator(*, status: str = Task.Status.CLAIMED, level: str = "admin", overlay: str = OVERLAY) -> Task:
    ticket = TicketFactory(overlay=overlay)
    task = Task.objects.create(ticket=ticket, session=SessionFactory(ticket=ticket), phase="coordinating")
    Task.objects.filter(pk=task.pk).update(status=status)
    task.refresh_from_db()
    task.merge_slack_origin(asker_level=level)
    return task


def _beat(task: Task, ago: timedelta = timedelta()) -> None:
    Task.objects.filter(pk=task.pk).update(heartbeat_at=timezone.now() - ago)


class TestTheResidentCoordinatorIsFreshWhileItBeatsAndHoldsALiveSession:
    def test_a_claimed_resident_that_beat_inside_the_bound_and_holds_a_live_session_is_fresh(self) -> None:
        seat = _coordinator()
        _beat(seat, FRESH_WITHIN / 2)

        heartbeat = read_heartbeat(OVERLAY, live_tasks={seat.pk})

        assert (heartbeat.seat, heartbeat.fresh, heartbeat.stale) == (seat, True, False)

    def test_a_claimed_resident_with_no_live_session_is_stale_however_recently_it_beat(self) -> None:
        seat = _coordinator()
        _beat(seat)

        heartbeat = read_heartbeat(OVERLAY, live_tasks=set())

        assert (heartbeat.seat, heartbeat.fresh, heartbeat.stale) == (seat, False, True)

    def test_a_claimed_resident_whose_beat_is_older_than_the_bound_is_stale_though_its_session_is_listed(self) -> None:
        seat = _coordinator()
        _beat(seat, FRESH_WITHIN * 2)

        heartbeat = read_heartbeat(OVERLAY, live_tasks={seat.pk})

        assert heartbeat.stale

    def test_a_worker_that_did_not_answer_leaves_the_beat_alone_to_decide(self) -> None:
        seat = _coordinator()
        _beat(seat, FRESH_WITHIN / 2)
        assert not read_heartbeat(OVERLAY, live_tasks=None).stale

        _beat(seat, FRESH_WITHIN * 2)
        assert read_heartbeat(OVERLAY, live_tasks=None).stale

    def test_a_claimed_resident_that_never_beat_is_stale(self) -> None:
        seat = _coordinator()

        assert read_heartbeat(OVERLAY, live_tasks={seat.pk}).stale

    def test_with_no_claimed_resident_there_is_no_seat_and_nothing_is_stale(self) -> None:
        _coordinator(status=Task.Status.PENDING)

        heartbeat = read_heartbeat(OVERLAY, live_tasks=set())

        assert (heartbeat.seat, heartbeat.fresh, heartbeat.stale) == (None, False, False)

    def test_a_colleagues_session_and_another_overlays_resident_are_not_the_seat(self) -> None:
        _coordinator(level="colleague")
        _coordinator(overlay="t3-other")

        assert read_heartbeat(OVERLAY, live_tasks=set()).seat is None


class TestWhatTheHeartbeatSays:
    def test_the_generation_counts_the_admin_coordinating_tasks_and_the_last_turn_is_the_latest_one_ended(self) -> None:
        first = _coordinator(status=Task.Status.COMPLETED)
        seat = _coordinator()
        _coordinator(level="colleague")
        ended = timezone.now() - timedelta(minutes=3)
        SessionCommand.objects.create(
            command_id="c1",
            ticket=first.ticket,
            task=first,
            text="hi",
            outcome="accepted_new_turn",
            turn_ended_at=ended,
        )
        _beat(seat)

        heartbeat = read_heartbeat(OVERLAY, live_tasks={seat.pk})

        assert (heartbeat.generation, heartbeat.last_turn_at) == (2, ended)

    def test_the_line_names_generation_state_and_last_turn_for_the_status_command(self) -> None:
        seat = _coordinator()

        stale = read_heartbeat(OVERLAY, live_tasks=set()).line()
        _beat(seat)
        fresh = read_heartbeat(OVERLAY, live_tasks={seat.pk}).line()

        assert f"generation 1, task {seat.pk}, stale" in stale
        assert f"generation 1, task {seat.pk}, fresh" in fresh
        assert "last turn: none" in fresh
