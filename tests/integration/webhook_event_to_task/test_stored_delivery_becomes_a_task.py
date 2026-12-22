"""ACCEPTANCE — a stored GitLab delivery with a registered handler ends as a Task.

The whole intake slice in one path: the shared ingest seam stores the delivery, the
commit enqueues the wake, the wake task body runs the real dispatch and persistence, and
the stored row is settled identity-only. When the wake cannot be enqueued, the next
scanner drain reaches the same end.
"""

from unittest.mock import patch

from django.db import OperationalError
from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django_tasks_db.models import DBTaskResult

from teatree.core.models import IncomingEvent, Task, Ticket
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest_response
from teatree.loop.domain_jobs import _global_dispatch_jobs
from teatree.loops import incoming_event_wake
from tests._incoming_event_handlers import (
    ISSUE_URL,
    STUB_ACTION,
    STUB_EVENT,
    TASKS_SETTING,
    loop_row,
    preset_admitting,
    registered,
)


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING, FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class TestStoredDeliveryBecomesATask(TestCase):
    def setUp(self) -> None:
        loop_row()
        preset_admitting(admitted=True)

    def deliver(self) -> int:
        record = gitlab_ingestion_record(
            {
                "object_kind": STUB_EVENT,
                "user": {"username": "colleague"},
                "project": {"id": 101, "path_with_namespace": "acme/widgets"},
                "object_attributes": {"action": STUB_ACTION},
            },
            delivery_id="e2e-1",
            event_header="",
            origin=IncomingEvent.Origin.WEBHOOK,
            occurred_at=None,
        )
        with self.captureOnCommitCallbacks(execute=True):
            return ingest_response(record).status_code

    def test_the_wake_task_turns_the_stored_delivery_into_a_task_and_settles_the_row(self) -> None:
        with registered():
            assert self.deliver() == 200
            wake = DBTaskResult.objects.get(
                task_path=incoming_event_wake.wake_incoming_event.module_path, status=TaskResultStatus.READY
            )
            assert not Task.objects.exists()

            incoming_event_wake.wake_incoming_event.call(**wake.args_kwargs["kwargs"])

        row = IncomingEvent.objects.get()
        assert row.processed_at is not None
        assert (row.body, row.payload_json) == ("", {})
        assert Ticket.objects.get().issue_url == ISSUE_URL
        assert Task.objects.count() == 1

    def test_when_the_wake_cannot_be_enqueued_the_next_scanner_drain_makes_the_task(self) -> None:
        with registered(), patch.object(incoming_event_wake, "wake_incoming_event") as wake:
            wake.enqueue.side_effect = OperationalError("server closed the connection unexpectedly")

            assert self.deliver() == 200
            assert IncomingEvent.objects.get().processed_at is None
            assert not Task.objects.exists()

            drain = next(job.scanner for job in _global_dispatch_jobs() if job.scanner.name == "incoming_events")
            drain.scan()

        assert IncomingEvent.objects.get().processed_at is not None
        assert Task.objects.count() == 1
