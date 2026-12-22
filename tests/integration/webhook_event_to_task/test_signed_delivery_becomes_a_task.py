"""ACCEPTANCE: a signed GitHub delivery with a registered handler ends as a Task, the receiver reacting to nothing.

The whole slice in one path: the receiver verifies and stores the delivery, the commit enqueues the wake, the wake
task runs the real dispatch, and the stored row is settled. When the wake cannot be enqueued, the next scanner
drain reaches the same end.
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.models import IncomingEvent, Task, Ticket
from teatree.loop.domain_jobs import _global_dispatch_jobs
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loops import incoming_event_wake
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_registry import GITHUB_HOOK_WEBHOOK
from teatree.utils.django_bootstrap import SESSIONLESS_MIDDLEWARE
from teatree.webhook_receiver.rate_limit import webhook_rate_limiter
from tests import _github_deliveries as deliveries
from tests._db_failure import database_failure
from tests._incoming_event_handlers import (
    ISSUE_URL,
    STUB_LOOP,
    TASKS_SETTING,
    loop_row,
    preset_admitting,
    registry_of,
    starts_ticket,
)

_COMMENT_HANDLER = EventHandler(
    source="github", event_name="issue_comment", actions=frozenset({"created"}), loop=STUB_LOOP, handle=starts_ticket
)


@override_settings(
    USE_TZ=True,
    TASKS=TASKS_SETTING,
    ROOT_URLCONF="teatree.webhook_receiver.urls",
    MIDDLEWARE=list(SESSIONLESS_MIDDLEWARE),
    WEBHOOK_FORGES=frozenset({"github"}),
    FACTORY_HANDLE_EVENTS_IN_PROCESS=False,
)
class TestSignedDeliveryBecomesATask(TestCase):
    def setUp(self) -> None:
        loop_row()
        preset_admitting(admitted=True)
        webhook_rate_limiter.cache_clear()
        secrets = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (secrets / GITHUB_HOOK_WEBHOOK.ids.cluster).write_text(deliveries.SECRET, encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {MOUNT_DIR_SETTING: str(secrets)}))

    def deliver(self) -> int:
        body = deliveries.body_of(deliveries.comment(when=timezone.now().isoformat()))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/hooks/github/",
                data=body,
                content_type="application/json",
                headers={
                    "X-GitHub-Delivery": "00000000-0000-4000-8000-0000000000e2",
                    "X-GitHub-Event": "issue_comment",
                    "X-GitHub-Hook-Installation-Target-Type": "repository",
                    "X-GitHub-Hook-Installation-Target-ID": str(deliveries.REPO_ID),
                    "X-Hub-Signature-256": deliveries.signature(body),
                },
            )
        return response.status_code

    def test_the_wake_task_turns_the_stored_delivery_into_a_task_and_settles_the_row(self) -> None:
        with registry_of(_COMMENT_HANDLER):
            assert self.deliver() == 200
            wake = DBTaskResult.objects.get(
                task_path=incoming_event_wake.wake_incoming_event.module_path, status=TaskResultStatus.READY
            )
            assert not Task.objects.exists()

            incoming_event_wake.wake_incoming_event.call(**wake.args_kwargs["kwargs"])

        assert IncomingEvent.objects.get().processed_at is not None
        assert Ticket.objects.get().issue_url == ISSUE_URL
        assert Task.objects.count() == 1

    def test_when_the_wake_cannot_be_enqueued_the_next_scanner_drain_makes_the_task(self) -> None:
        with registry_of(_COMMENT_HANDLER), patch.object(incoming_event_wake, "wake_incoming_event") as wake:
            wake.enqueue.side_effect = database_failure()

            assert self.deliver() == 200
            assert IncomingEvent.objects.get().processed_at is None
            assert not Task.objects.exists()

            drain = next(job.scanner for job in _global_dispatch_jobs() if job.scanner.name == "incoming_events")
            drain.scan()

        assert IncomingEvent.objects.get().processed_at is not None
        assert Task.objects.count() == 1
