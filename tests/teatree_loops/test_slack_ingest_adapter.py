"""A recorded Slack DM or mention is also one ledger row through ``ingest``; the cycle's queue and wake are unchanged."""

from unittest.mock import patch

import django.test
from django.tasks import TaskResultStatus
from django_tasks_db.models import DBTaskResult

from teatree.core.models import IncomingEvent, PendingChatInjection, Task
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loops import incoming_event_wake, slack_inbound
from teatree.loops.slack_inbound import record_slack_dm, reset_dm_recorders
from teatree.task_queues import tasks_setting
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_SLACK_ID, FakeSlack

_DB_TASKS = tasks_setting()

_DM: RawAPIDict = {
    "type": "message",
    "channel_type": "im",
    "ts": "1794299500.000200",
    "channel": "D0OWNERDM01",
    "user": OWNER_SLACK_ID,
    "text": "what is running?",
}
_MENTION: RawAPIDict = {
    "type": "app_mention",
    "ts": "1800000200.000200",
    "thread_ts": "1800000100.000100",
    "channel": "C0LOGS0001",
    "user": OWNER_SLACK_ID,
    "text": "<@U_BOT_SELF> status?",
}


@django.test.override_settings(USE_TZ=True, TASKS=_DB_TASKS)
class TestARecordedMessageIsOneLedgerRow(django.test.TestCase):
    def setUp(self) -> None:
        reset_dm_recorders()
        self.slack = FakeSlack()
        self.addCleanup(reset_dm_recorders)
        for target in (
            patch.object(slack_inbound, "messaging_from_overlay", return_value=self.slack),
            patch.object(slack_inbound, "wake_slack_answer"),
        ):
            target.start()
            self.addCleanup(target.stop)

    @staticmethod
    def _incoming_event_wakes() -> int:
        return DBTaskResult.objects.filter(
            task_path=incoming_event_wake.wake_incoming_event.module_path, status=TaskResultStatus.READY
        ).count()

    def test_a_dm_creates_one_event_with_the_message_fields(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", dict(_DM))

        event = IncomingEvent.objects.get()
        assert (event.source, event.channel_ref, event.thread_ref, event.actor, event.body) == (
            "slack",
            "D0OWNERDM01",
            "",
            OWNER_SLACK_ID,
            "what is running?",
        )
        assert event.received_at is not None
        assert event.idempotency_key == "slack:D0OWNERDM01:1794299500.000200"

    def test_a_mention_creates_one_event_carrying_the_thread_root(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", dict(_MENTION))

        event = IncomingEvent.objects.get()
        assert (event.event_name, event.channel_ref, event.thread_ref) == (
            "app_mention",
            "C0LOGS0001",
            "1800000100.000100",
        )

    def test_the_same_message_delivered_live_and_again_by_catch_up_is_one_event_one_row_one_task(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", dict(_DM))
        assert record_slack_dm("demo", dict(_DM)) is False
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.slack)
        record_slack_dm("demo", dict(_DM))
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.slack)

        assert (IncomingEvent.objects.count(), PendingChatInjection.objects.count(), Task.objects.count()) == (1, 1, 1)

    def test_an_event_from_an_unregistered_sender_is_stored_processed_and_wakes_no_handler(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", {**_DM, "user": "U_STRANGER"})

        event = IncomingEvent.objects.get()
        assert event.processed_at is not None
        assert self._incoming_event_wakes() == 0

    def test_an_admin_event_is_also_left_to_the_answer_cycle_not_the_generic_drain(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", dict(_DM))

        assert IncomingEvent.objects.unprocessed().count() == 0

    def test_a_mention_by_a_non_admin_makes_no_row_and_no_event(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", {**_MENTION, "user": "U_STRANGER"})

        assert (IncomingEvent.objects.count(), PendingChatInjection.objects.count()) == (0, 0)

    def test_the_bots_own_dm_is_not_ledgered(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", {**_DM, "user": "U_BOT_SELF"})

        assert IncomingEvent.objects.count() == 0

    def test_a_failing_ingest_leaves_the_row_and_the_wake(self) -> None:
        with patch.object(slack_inbound, "ingest", side_effect=RuntimeError("ledger unavailable")):
            slack_inbound.record_and_wake_slack_answer("demo", dict(_DM))

        assert PendingChatInjection.objects.count() == 1
        slack_inbound.wake_slack_answer.enqueue.assert_called_once_with()

    def test_two_events_five_seconds_apart_both_wake_the_answer_cycle(self) -> None:
        slack_inbound.record_and_wake_slack_answer("demo", dict(_DM))
        slack_inbound.record_and_wake_slack_answer("demo", {**_DM, "ts": "1794299505.000300"})

        assert IncomingEvent.objects.count() == 2
        assert slack_inbound.wake_slack_answer.enqueue.call_count == 2
