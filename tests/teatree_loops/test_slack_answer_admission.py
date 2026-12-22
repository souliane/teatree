"""The Slack-answer cycle runs only while the active preset admits the ``inbox`` loop."""

import io
import json
from unittest import mock

import django.test
from django.core.management import call_command
from django.tasks import TaskResultStatus
from django_tasks_db.models import DBTaskResult

from teatree.core.models import DmContext, Loop, Mode, ModeOverride, PendingChatInjection
from teatree.loops import timer_reconciler
from teatree.task_queues import tasks_setting
from tests._t3_master_env import worker_owns_t3_master
from tests.teatree_loops.mode_scenarios import LOOP, ModeWithoutOverrideMixin

_MESSAGING = "teatree.core.backend_factory.messaging_from_overlay"


@django.test.override_settings(USE_TZ=True, TASKS=tasks_setting())
class TestSlackAnswerFollowsTheInboxVerdict(ModeWithoutOverrideMixin):
    def setUp(self) -> None:
        super().setUp()
        DBTaskResult.objects.all().delete()
        PendingChatInjection.record(channel="D1", slack_ts="1.0", text="status?", context=DmContext(user_id="U1"))

    def _queued_wakes(self) -> int:
        return DBTaskResult.objects.filter(
            task_path=timer_reconciler.wake_slack_answer.module_path, status=TaskResultStatus.READY
        ).count()

    def test_a_masked_inbox_runs_no_cycle_and_leaves_the_message_queued(self) -> None:
        self.activate_away_schedule_slot()

        with mock.patch(_MESSAGING) as messaging:
            chain = timer_reconciler.run_slack_answer.func()
            wake = timer_reconciler.wake_slack_answer.func()

        assert chain == {"skipped_inbox_masked": 1}
        assert wake == {"skipped_inbox_masked": 1}
        messaging.assert_not_called()
        assert PendingChatInjection.loop_unreplied().count() == 1
        assert self._queued_wakes() == 0
        successor = DBTaskResult.objects.filter(
            task_path=timer_reconciler.run_slack_answer.module_path, status=TaskResultStatus.READY
        )
        assert successor.count() == 1

    def test_the_token_outage_preset_keeps_the_cycle_running_for_receipt_routing_and_no_model_replies(self) -> None:
        Mode.objects.create(name="token-outage", entries={LOOP: False})
        ModeOverride.objects.set_override("token-outage", reason="usage window parked")

        with mock.patch(_MESSAGING, return_value=None):
            chain = timer_reconciler.run_slack_answer.func()
            wake = timer_reconciler.wake_slack_answer.func()

        assert chain["processed"] == 1
        assert wake["processed"] == 1

    def test_any_other_preset_still_masks_the_cycle(self) -> None:
        Mode.objects.create(name="maintenance", entries={LOOP: False})
        ModeOverride.objects.set_override("maintenance", reason="deploy")

        with mock.patch(_MESSAGING) as messaging:
            assert timer_reconciler.run_slack_answer.func() == {"skipped_inbox_masked": 1}
        messaging.assert_not_called()

    def test_a_manual_off_still_masks_the_cycle_under_the_token_outage_preset(self) -> None:
        Mode.objects.create(name="token-outage", entries={LOOP: False})
        ModeOverride.objects.set_override("token-outage", reason="usage window parked")
        Loop.objects.filter(name=LOOP).update(enabled=False)

        with mock.patch(_MESSAGING) as messaging:
            assert timer_reconciler.run_slack_answer.func() == {"skipped_inbox_masked": 1}
        messaging.assert_not_called()

    def test_an_admitted_inbox_runs_the_cycle(self) -> None:
        self.use_l0_default_mode()

        with mock.patch(_MESSAGING, return_value=None):
            chain = timer_reconciler.run_slack_answer.func()
            wake = timer_reconciler.wake_slack_answer.func()

        assert chain["processed"] == 1
        assert wake["processed"] == 1

    def test_the_command_slot_refuses_a_masked_inbox(self) -> None:
        self.activate_away_schedule_slot()
        out = io.StringIO()

        with worker_owns_t3_master(), mock.patch(_MESSAGING) as messaging:
            call_command("loop_slack_answer", json_output=True, stdout=out)

        report = json.loads(out.getvalue())
        assert report["skipped"] is True
        assert "inbox" in report["skipped_reason"]
        messaging.assert_not_called()
        assert PendingChatInjection.loop_unreplied().count() == 1
