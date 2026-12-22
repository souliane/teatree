"""The worker publishes the factory's figures from its own admission reading, at most every 15 s."""

import datetime as dt
import importlib
import socket
from unittest import mock

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from teatree.agents.live_control import LiveTask
from teatree.agents.live_registry import shared_registry
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_pressure import QuotaSignal
from teatree.core.models import FactoryFigures, Task
from teatree.core.signals import _auto_enqueue_task
from teatree.loops.worker_beats import run_worker_beats
from tests.factories import TaskFactory
from tests.teatree_agents._live_owner import OwnerLoop
from tests.teatree_agents._sdk_fake import InterruptibleSession

importlib.import_module("teatree.loops.worker")  # importing the worker registers its beats

GIB = 1024**3
_WEEK = 7 * 24 * 3600


def _metric(value: float, *, age: float = 3.0) -> dict[str, float | str | None]:
    return {"value": value, "source": "/proc/x", "age": age, "scope": "host:abc", "danger": None}


_MEASURED = {
    "memory.total": _metric(62.0),
    "memory.available": _metric(40.0),
    "disk.total": _metric(500 * GIB),
    "disk.available": _metric(300 * GIB),
    "load": _metric(2.5),
    "cores": _metric(8),
}

_FRESH_QUOTA = QuotaSignal(
    fresh=True,
    all_accounts_exhausted=False,
    weekly_utilization=0.1,
    short_utilization=0.1,
    seconds_to_weekly_reset=_WEEK * 0.5,
)


class TestTheFactoryFiguresBeat(TestCase):
    def setUp(self) -> None:
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        for target, replacement in (
            ("teatree.core.agent_admission.read_quota_signal", _FRESH_QUOTA),
            ("teatree.core.agent_admission.read_capacity", Decision(4, "headroom", 20, hold=False, inputs=_MEASURED)),
        ):
            probe = mock.patch(target, return_value=replacement)
            probe.start()
            self.addCleanup(probe.stop)

    def test_the_beat_publishes_the_workers_seats_queue_and_host_figures_as_one_row(self) -> None:
        TaskFactory.create_batch(3, status=Task.Status.PENDING)
        TaskFactory(status=Task.Status.COMPLETED)

        run_worker_beats()

        row = FactoryFigures.objects.get()
        assert row.worker == socket.gethostname()
        assert (row.figures["seats_total"], row.figures["seats_bound"], row.figures["queued"]) == (4, 20, 3)
        assert (row.figures["memory_used_gib"], row.figures["disk_used_gib"], row.figures["load"]) == (22.0, 200.0, 2.5)

    def test_the_beat_publishes_the_sessions_the_live_registry_holds(self) -> None:
        live = LiveTask(pk=7, ticket=3, phase="coding", harness="claude_sdk", model="m")
        with OwnerLoop(shared_registry(), live, InterruptibleSession([], session_id="published")):
            run_worker_beats()

        (published,) = FactoryFigures.objects.get().live_sessions
        assert (published["task"], published["phase"], published["attempt"]) == (7, "coding", live.fence.attempt)

    def test_a_row_published_a_moment_ago_is_left_as_it_is(self) -> None:
        run_worker_beats()
        recent = timezone.now() - dt.timedelta(seconds=5)
        FactoryFigures.objects.update(published_at=recent)

        run_worker_beats()

        assert FactoryFigures.objects.get().published_at == recent

    def test_a_row_older_than_the_interval_is_published_again(self) -> None:
        run_worker_beats()
        FactoryFigures.objects.update(published_at=timezone.now() - dt.timedelta(seconds=16))
        TaskFactory(status=Task.Status.PENDING)

        run_worker_beats()

        assert FactoryFigures.objects.get().figures["queued"] == 1

    def test_a_failed_admission_read_leaves_the_beat_running_and_the_old_row_in_place(self) -> None:
        run_worker_beats()
        before = FactoryFigures.objects.get()
        FactoryFigures.objects.update(published_at=timezone.now() - dt.timedelta(seconds=60))
        with mock.patch("teatree.core.agent_admission.read_capacity", side_effect=OSError("no /proc")):
            run_worker_beats()

        assert FactoryFigures.objects.get().figures == before.figures
