"""An accepted GitLab event leaves one identity row and is handled at once; the row settles with the handling.

The handler is a recording stub; the ingest entry point, the registry, the loop admission and the table run for real.
"""

import datetime as dt
from dataclasses import dataclass, field
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.managers_inbound import REPLAY_WINDOW
from teatree.core.models import ForgeIngestCounter, IncomingEvent, Task
from teatree.core.views._gitlab_poll_payload import note_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, IngestOutcome, ingest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from tests._incoming_event_handlers import STUB_LOOP, TASKS_SETTING, loop_row, preset_admitting, registry_of

PROJECT = "team/project"
PROJECT_PAYLOAD = {"id": 101, "path_with_namespace": PROJECT}
NOTE_UPDATED = "2026-11-25T10:00:00.000Z"


def _record(delivery: str, *, kind: str = "note") -> IngestionRecord:
    payload = {
        "object_kind": kind,
        "user": {"username": "colleague"},
        "project": PROJECT_PAYLOAD,
        "object_attributes": {"action": "create", "id": 50, "iid": 7, "updated_at": "2026-11-25 10:00:00 UTC"},
        "merge_request": {"iid": 7},
    }
    return gitlab_ingestion_record(
        payload, delivery_id=delivery, event_header="", origin=IncomingEvent.Origin.RELAY, occurred_at=None
    )


def _polled_note() -> IngestionRecord:
    note = {"id": 50, "body": "text", "author": {"username": "colleague"}, "created_at": NOTE_UPDATED}
    return gitlab_ingestion_record(
        note_payload(PROJECT_PAYLOAD, {**note, "updated_at": NOTE_UPDATED}, merge_request={"iid": 7}),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )


@dataclass
class RecordingHandler:
    seen: list[str] = field(default_factory=list)
    fails: bool = False

    def __call__(self, event: IncomingEvent) -> list[ScanSignal]:
        self.seen.append(f"{event.channel_ref}!{event.thread_ref}")
        if self.fails:
            msg = "the target could not be reached"
            raise RuntimeError(msg)
        return []


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class TestAnOrdinaryEvent(TestCase):
    def setUp(self) -> None:
        loop_row()
        preset_admitting(admitted=True)
        self.handler = RecordingHandler()
        handler = EventHandler(source="gitlab", event_name="note", loop=STUB_LOOP, handle=self.handler)
        self.enterContext(registry_of(handler))

    def test_is_handled_at_once_and_leaves_one_settled_identity_row(self) -> None:
        assert ingest(_record("d-1")) is IngestOutcome.NEW

        assert self.handler.seen == [f"{PROJECT}!7"]
        (row,) = IncomingEvent.objects.all()
        assert (row.idempotency_key, row.origin, row.event_name, row.action, row.outcome) == (
            "gitlab:101:note:50:1795600800:create",
            IncomingEvent.Origin.RELAY,
            "note",
            "create",
            IncomingEvent.Outcome.HANDLED,
        )
        assert (row.processed_at is not None, row.body, row.payload_json) == (True, "", {})

    def test_delivered_twice_is_handled_once(self) -> None:
        ingest(_record("d-1"))

        assert ingest(_record("d-1")) is IngestOutcome.DUPLICATE
        assert len(self.handler.seen) == 1
        assert IncomingEvent.objects.count() == 1

    def test_a_poll_of_the_same_change_long_after_its_delivery_adds_no_row_and_runs_no_reaction(self) -> None:
        ingest(_record("d-1"))
        IncomingEvent.objects.update(received_at=timezone.now() - dt.timedelta(minutes=20))

        assert ingest(_polled_note()) is IngestOutcome.DUPLICATE
        assert len(self.handler.seen) == 1
        assert IncomingEvent.objects.count() == 1

    def test_a_webhook_delivery_older_than_the_replay_window_is_settled_as_replayed_and_never_handled(self) -> None:
        record = gitlab_ingestion_record(
            {
                "object_kind": "note",
                "user": {"username": "colleague"},
                "project": PROJECT_PAYLOAD,
                "object_attributes": {"action": "create", "id": 51, "updated_at": "2026-11-01 10:00:00 UTC"},
                "merge_request": {"iid": 7},
            },
            delivery_id="d-old",
            event_header="",
            origin=IncomingEvent.Origin.WEBHOOK,
            occurred_at=timezone.now() - REPLAY_WINDOW - dt.timedelta(days=1),
        )

        assert ingest(record) is IngestOutcome.NEW

        assert self.handler.seen == []
        (row,) = IncomingEvent.objects.all()
        assert (row.outcome, row.processed_at is not None, row.payload_json) == (
            IncomingEvent.Outcome.REPLAYED,
            True,
            {},
        )

    def test_counts_each_delivery_received_and_each_repeat_of_one_a_duplicate_but_never_a_poll(self) -> None:
        with patch("teatree.core.views._webhook_persistence.count_ingest") as counted:
            ingest(_record("d-1"))
            ingest(_record("d-1"))
            ingest(_polled_note())

        kinds = [call.args[0] for call in counted.call_args_list]
        assert (kinds.count("gitlab:received"), kinds.count("gitlab:duplicate")) == (2, 1)

    def test_with_no_handler_leaves_one_settled_identity_row_starts_no_work_and_is_counted(self) -> None:
        assert ingest(_record("d-2", kind="merge_request")) is IngestOutcome.NEW

        assert self.handler.seen == []
        (row,) = IncomingEvent.objects.all()
        assert (row.origin, row.event_name, row.action, row.outcome, row.body, row.payload_json) == (
            IncomingEvent.Origin.RELAY,
            "merge_request",
            "create",
            IncomingEvent.Outcome.NO_HANDLER,
            "",
            {},
        )
        assert row.processed_at is not None
        assert Task.objects.count() == 0
        assert "gitlab:no_handler" in set(ForgeIngestCounter.objects.values_list("kind", flat=True))

    def test_whose_handler_raises_is_kept_unsettled_with_its_payload_for_the_drain(self) -> None:
        self.handler.fails = True

        ingest(_record("d-3"))

        (row,) = IncomingEvent.objects.all()
        assert (row.idempotency_key, row.processed_at, row.attempts) == (
            "gitlab:101:note:50:1795600800:create",
            None,
            1,
        )
        assert row.payload_json["object_kind"] == "note"

    def test_that_cannot_even_be_judged_is_kept_unsettled_and_a_resend_is_not_dropped(self) -> None:
        with patch("teatree.loop.incoming_event_handling.loop_admits", side_effect=OperationalError("locked")):
            ingest(_record("d-7"))

        assert IncomingEvent.objects.filter(processed_at__isnull=True).count() == 1
        assert self.handler.seen == []

    def test_whose_loop_is_held_is_kept_unsettled_and_not_handled(self) -> None:
        preset_admitting(admitted=False)

        ingest(_record("d-4"))

        assert self.handler.seen == []
        assert IncomingEvent.objects.filter(processed_at__isnull=True).count() == 1

    @override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
    def test_in_a_process_that_cannot_run_handlers_is_kept_unsettled_for_the_worker_and_is_not_a_no_handler(
        self,
    ) -> None:
        with patch("teatree.core.views._webhook_persistence.count_ingest") as counted:
            ingest(_record("d-5"))

        assert self.handler.seen == []
        assert IncomingEvent.objects.filter(processed_at__isnull=True).count() == 1
        assert "gitlab:no_handler" not in [call.args[0] for call in counted.call_args_list]

    def test_already_stored_for_a_retry_is_not_handled_a_second_time(self) -> None:
        self.handler.fails = True
        ingest(_record("d-6"))
        self.handler.fails = False

        assert ingest(_record("d-6")) is IngestOutcome.DUPLICATE
        assert len(self.handler.seen) == 1
        assert IncomingEvent.objects.count() == 1


def _pipeline(*, origin: str = IncomingEvent.Origin.RELAY, occurred_at: dt.datetime | None = None) -> IngestionRecord:
    payload = {
        "object_kind": "pipeline",
        "project": PROJECT_PAYLOAD,
        "merge_request": {"iid": 7},
        "object_attributes": {"id": 900, "status": "failed", "sha": "a" * 40},
    }
    return gitlab_ingestion_record(
        payload, delivery_id="d-9", event_header="Pipeline Hook", origin=origin, occurred_at=occurred_at
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING, FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class TestACiStatus(TestCase):
    def setUp(self) -> None:
        loop_row()
        preset_admitting(admitted=True)
        self.handler = RecordingHandler()
        handler = EventHandler(source="gitlab", event_name="pipeline", loop=STUB_LOOP, handle=self.handler)
        self.enterContext(registry_of(handler))

    def test_runs_its_reaction_on_each_delivery_and_is_never_stored(self) -> None:
        assert [ingest(_pipeline()), ingest(_pipeline())] == [IngestOutcome.SIGNALLED] * 2

        assert self.handler.seen == [f"{PROJECT}!7"] * 2
        assert IncomingEvent.objects.count() == 0

    def test_delivered_later_than_the_replay_window_reaches_no_reaction(self) -> None:
        late = timezone.now() - REPLAY_WINDOW - dt.timedelta(hours=1)

        assert ingest(_pipeline(origin=IncomingEvent.Origin.WEBHOOK, occurred_at=late)) is IngestOutcome.SIGNALLED

        assert (self.handler.seen, IncomingEvent.objects.count()) == ([], 0)

    def test_one_that_cannot_be_read_is_dropped_without_a_dead_letter_row(self) -> None:
        record = _pipeline()
        record.dead_letter_reason = "it names no time"

        assert ingest(record) is IngestOutcome.SIGNALLED

        assert (self.handler.seen, IncomingEvent.objects.count()) == ([], 0)

    def test_a_reaction_that_raises_does_not_fail_the_receipt(self) -> None:
        self.handler.fails = True

        assert ingest(_pipeline()) is IngestOutcome.SIGNALLED

        assert (len(self.handler.seen), IncomingEvent.objects.count()) == (1, 0)

    def test_a_loop_the_preset_switches_off_reaches_no_reaction(self) -> None:
        preset_admitting(admitted=False)

        assert ingest(_pipeline()) is IngestOutcome.SIGNALLED

        assert (self.handler.seen, IncomingEvent.objects.count()) == ([], 0)
