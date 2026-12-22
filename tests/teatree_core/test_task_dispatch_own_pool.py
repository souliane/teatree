"""Work on a person's own pool is booked and run while the instance's tokens are out; instance work still waits."""

import datetime as dt
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.core import agent_admission as gate_mod
from teatree.core import agent_runner
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_governor import QuotaSignal
from teatree.core.models import ConfigSetting, Loop, Mode, ModeOverride, OperatorIdentity, Session, Task, Ticket
from teatree.core.models.loop_preset import TOKEN_OUTAGE_PRESET
from teatree.core.tasks import execute_task
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL

_OVERLAY = "t3-teatree"
_SPENT = QuotaSignal(
    fresh=True,
    all_accounts_exhausted=True,
    weekly_utilization=1.0,
    short_utilization=1.0,
    seconds_to_weekly_reset=3600.0,
)


class _OwnPoolCase(TestCase):
    quota: QuotaSignal = HEALTHY_QUOTA_SIGNAL

    def setUp(self) -> None:
        self.enterContext(patch.object(gate_mod, "read_quota_signal", return_value=self.quota))
        self.enterContext(
            patch.object(gate_mod, "read_capacity", return_value=Decision(4, "headroom", 4, hold=False, inputs={}))
        )
        alice = get_user_model().objects.create_user("alice", email="", password="unused")
        OperatorIdentity.objects.create(user=alice, platform="github", handle="alice")
        self.runner = MagicMock()
        self.enterContext(patch.object(agent_runner, "get_agent_runner", return_value=self.runner))

    def _queued(self, requester: str) -> tuple[Task, bool]:
        """The task saved for *requester*, and whether the admission walk enqueued it."""
        ticket = Ticket.objects.create(overlay=_OVERLAY)
        if requester:
            ticket.record_requester(requester)
        with patch.object(task_dispatch_mod, "execute_task") as job:
            task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        task.refresh_from_db()
        return task, job.using.return_value.enqueue.called

    def _runs(self, task: Task) -> bool:
        self.runner.reset_mock()
        result = execute_task.call(task.pk, "coding")
        return "skipped" not in result and self.runner.called

    def assert_only_the_persons_work_goes(self) -> None:
        (own, own_queued), (instance, instance_queued) = self._queued("github:alice"), self._queued("")

        assert own.admitted_at is not None
        assert own_queued
        assert instance.admitted_at is None
        assert not instance_queued
        assert self._runs(own)
        assert not self._runs(instance)


class TestTheInstanceQuotaIsSpent(_OwnPoolCase):
    quota = _SPENT

    def test_a_persons_own_pool_work_is_booked_and_runs_while_instance_work_waits(self) -> None:
        self.assert_only_the_persons_work_goes()

    def test_a_persons_own_pool_work_takes_a_seat_the_instance_pace_closed(self) -> None:
        running = Ticket.objects.create(overlay=_OVERLAY)
        with patch.object(task_dispatch_mod, "execute_task"):
            Task.objects.create(
                ticket=running,
                session=Session.objects.create(ticket=running),
                phase="coding",
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() + dt.timedelta(hours=1),
            )

        self.assert_only_the_persons_work_goes()


class TestTheAutomaticTokenOutageIsEngaged(_OwnPoolCase):
    def setUp(self) -> None:
        super().setUp()
        entries = {name: name == "inbox" for name in Loop.objects.values_list("name", flat=True)}
        Mode.objects.update_or_create(name=TOKEN_OUTAGE_PRESET, defaults={"entries": entries})
        assert ModeOverride.objects.auto_engage_token_outage(resets_at=timezone.now() + dt.timedelta(hours=2))

    def test_a_persons_own_pool_work_is_booked_and_runs_while_instance_work_waits(self) -> None:
        self.assert_only_the_persons_work_goes()


class TestAFrozenWorker(_OwnPoolCase):
    def test_it_holds_a_queued_job_without_reading_its_task_row(self) -> None:
        task, _ = self._queued("github:alice")
        ConfigSetting.objects.set_value("worker_quiescing", value=True)

        with patch.object(Task.objects, "get", side_effect=AssertionError("the task row was read")):
            result = execute_task.call(task.pk, "coding")

        assert "admission blocked" in result["skipped"]
        self.runner.assert_not_called()
