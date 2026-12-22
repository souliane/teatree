"""The resident coordinator's heartbeat is readable by command and by the box probe, and never written."""

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agents.coordinator_heartbeat import FRESH_WITHIN
from teatree.box_probe.box_probe_rows import COORDINATOR_CHECK, State
from teatree.box_probe.box_probe_work import coordinator_row
from teatree.core.models import Task
from tests.factories import SessionFactory, TicketFactory


def _resident() -> Task:
    ticket = TicketFactory(overlay="t3-teatree")
    task = Task.objects.create(ticket=ticket, session=SessionFactory(ticket=ticket), phase="coordinating")
    task.merge_slack_origin(asker_level="admin")
    return task


def _seat(*, beat_ago: timedelta) -> Task:
    task = _resident()
    Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED, heartbeat_at=timezone.now() - beat_ago)
    task.refresh_from_db()
    return task


def _workers_listing(*task_pks: int):
    client = Mock()
    client.sessions.return_value = [{"task": pk} for pk in task_pks]
    return patch("teatree.agents.coordinator_heartbeat.LiveClient", return_value=client)


def _status(*argv: str) -> tuple[int, str]:
    out = StringIO()
    code = 0
    try:
        call_command("coordinator", "status", *argv, stdout=out)
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    return code, out.getvalue()


class TestTheStatusCommand(TestCase):
    def test_a_fresh_resident_prints_its_generation_and_exits_zero(self) -> None:
        seat = _seat(beat_ago=timedelta(seconds=10))

        with _workers_listing(seat.pk):
            code, printed = _status()

        assert code == 0
        assert f"generation 1, task {seat.pk}, fresh" in printed

    def test_a_resident_the_worker_does_not_list_is_stale_and_exits_one_in_json_too(self) -> None:
        _seat(beat_ago=timedelta(seconds=10))

        with _workers_listing():
            code, printed = _status("--json")

        assert code == 1
        assert json.loads(printed)["stale"] is True

    def test_no_seat_claimed_is_not_stale(self) -> None:
        with _workers_listing():
            code, printed = _status()

        assert (code, "no seat claimed" in printed) == (0, True)

    def test_a_resident_waiting_for_the_seat_is_reported_queued_with_its_task_and_is_not_stale(self) -> None:
        queued = _resident()

        with _workers_listing():
            code, printed = _status()
            _, as_json = _status("--json")

        assert code == 0
        assert f"queued, task {queued.pk}" in printed
        assert "no seat claimed" not in printed
        assert (json.loads(as_json)["queued"], json.loads(as_json)["stale"]) == (queued.pk, False)


class TestTheProbeRow(TestCase):
    def test_a_fresh_resident_is_ok_and_a_stale_one_or_none_is_a_warning_never_red(self) -> None:
        seat = _seat(beat_ago=timedelta(seconds=10))
        with _workers_listing(seat.pk):
            fresh = coordinator_row()
        Task.objects.filter(pk=seat.pk).update(heartbeat_at=timezone.now() - FRESH_WITHIN * 2)
        with _workers_listing(seat.pk):
            stale = coordinator_row()
        Task.objects.all().delete()
        with _workers_listing():
            none = coordinator_row()

        assert [(row.check, row.state) for row in (fresh, stale, none)] == [
            (COORDINATOR_CHECK, State.OK),
            (COORDINATOR_CHECK, State.WARN),
            (COORDINATOR_CHECK, State.WARN),
        ]

    def test_a_resident_waiting_for_the_seat_is_named_queued_not_absent(self) -> None:
        queued = _resident()

        with _workers_listing():
            row = coordinator_row()

        assert (row.check, row.state) == (COORDINATOR_CHECK, State.WARN)
        assert f"queued, task {queued.pk}" in row.detail
        assert "no resident coordinator holds the seat" not in row.detail
