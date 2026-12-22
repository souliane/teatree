"""A live DB failure is not an un-migrated install.

``IncomingEventsScanner`` swallows the queue read so a pre-migration install
does not spam a per-tick traceback. Catching the whole ``OperationalError`` /
``ProgrammingError`` classes swallowed a lock timeout and a dropped connection
too — the tick reported a clean empty scan while the queue was unreadable,
which is exactly the silent-empty the contract in its own comment forbids.

Matching the missing-relation *wording* alone still swallowed a live failure
that merely shares it — an absent database, another table's absence — so the
scanner's own table name is what separates the two.
"""

import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.db import OperationalError, ProgrammingError
from django.test import TestCase, override_settings

from teatree.core.models import IncomingEvent
from teatree.core.views import _webhook_persistence, _webhook_spool
from teatree.loop.scanners.incoming_events import EVENT_TABLE, IncomingEventsScanner
from tests._db_failure import database_failure

_QUEUE_READ = "teatree.core.managers_inbound.IncomingEventQuerySet.unprocessed"


class TestQueueReadFailureClassification(TestCase):
    """Only the missing-relation wording degrades to a silent skip."""

    def test_missing_relation_is_a_silent_skip(self) -> None:
        error = ProgrammingError('relation "teatree_incoming_event" does not exist')
        with patch(_QUEUE_READ, side_effect=error):
            assert IncomingEventsScanner().scan() == []

    def test_lock_timeout_propagates(self) -> None:
        with (
            patch(_QUEUE_READ, side_effect=database_failure()),
            pytest.raises(OperationalError),
        ):
            IncomingEventsScanner().scan()

    def test_absent_database_propagates(self) -> None:
        error = OperationalError('FATAL:  database "teatree" does not exist')
        with patch(_QUEUE_READ, side_effect=error), pytest.raises(OperationalError):
            IncomingEventsScanner().scan()

    def test_a_different_missing_table_propagates(self) -> None:
        error = ProgrammingError('relation "django_migrations" does not exist')
        with patch(_QUEUE_READ, side_effect=error), pytest.raises(ProgrammingError):
            IncomingEventsScanner().scan()

    def test_the_pinned_table_name_matches_the_model(self) -> None:
        assert IncomingEvent._meta.db_table == EVENT_TABLE

    def test_a_readable_queue_is_unaffected(self) -> None:
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.CI,
            actor="alice",
            channel_ref="C-eng",
            thread_ref="thread-1",
            body="pipeline succeeded",
            payload_json={"status": "success"},
            idempotency_key="ci:probe",
        )

        assert [signal.kind for signal in IncomingEventsScanner().scan()] == ["incoming_event.recorded"]


class TestSpoolDrainOnTheTick(TestCase):
    def test_a_tick_records_the_deliveries_a_locked_database_made_the_receiver_spool(self) -> None:
        with TemporaryDirectory(prefix="t3-spool-") as directory, override_settings(WEBHOOK_SPOOL_DIR=directory):
            record = _webhook_persistence.IngestionRecord(
                source="github",
                idempotency_key="github:spooled-1",
                event_name="issues",
                action="edited",
                origin="webhook",
                settled=True,
            )
            with patch.object(_webhook_persistence, "ingest", side_effect=database_failure()):
                assert _webhook_persistence.ingest_response(record).status_code == 202
            assert not IncomingEvent.objects.filter(idempotency_key="github:spooled-1").exists()

            IncomingEventsScanner().scan()

            assert IncomingEvent.objects.filter(idempotency_key="github:spooled-1").count() == 1
            assert not list(Path(directory).glob("*.json"))


class HandledSpoolDispatch:
    def handles(self, record: _webhook_persistence.IngestionRecord) -> bool:
        return record.source == "github"

    def wake(self, event_pk: int) -> None:
        del event_pk


class TestPoisonedSpoolDrainOnTheTick(TestCase):
    def test_a_naive_timestamp_file_cannot_starve_spooled_or_live_events_quarantined(self) -> None:
        self.check_poisoned_spool_tick(quarantine_fails=False)

    def test_a_naive_timestamp_file_cannot_starve_spooled_or_live_events_move_failed(self) -> None:
        self.check_poisoned_spool_tick(quarantine_fails=True)

    def check_poisoned_spool_tick(self, *, quarantine_fails: bool) -> None:
        with TemporaryDirectory(prefix="t3-spool-") as directory, override_settings(WEBHOOK_SPOOL_DIR=directory):
            spool = Path(directory)
            key = "github:poisoned"
            assert _webhook_spool.spool(
                key,
                {"source": "github", "idempotency_key": key, "origin": "webhook", "occurred_at": "2026-11-03T12:00:00"},
            )
            (bad,) = _webhook_spool.pending(10)
            contents = bad.read_text()
            os.utime(bad, (0, 0))
            assert _webhook_spool.spool("github:good", {"source": "github", "idempotency_key": "github:good"})
            assert _webhook_spool.pending(10)[0] == bad
            live = IncomingEvent.objects.create(
                source=IncomingEvent.Source.CI,
                idempotency_key="ci:live",
                body="pipeline succeeded",
            )
            move = patch.object(Path, "replace", side_effect=PermissionError("read-only volume"))

            with (
                patch.object(_webhook_persistence._INGEST, "dispatch", HandledSpoolDispatch()),
                move if quarantine_fails else nullcontext(),
                self.assertLogs(_webhook_persistence.logger, level="ERROR") as logs,
            ):
                signals = IncomingEventsScanner().scan()

            assert [(signal.kind, signal.payload["event_id"]) for signal in signals] == [
                ("incoming_event.recorded", live.pk)
            ]
            live.refresh_from_db()
            assert live.processed_at is not None
            good = IncomingEvent.objects.get(idempotency_key="github:good")
            assert good.processed_at is not None
            assert not IncomingEvent.objects.filter(idempotency_key="github:poisoned").exists()
            preserved = bad if quarantine_fails else spool / "quarantine" / bad.name
            assert preserved.read_text() == contents
            assert _webhook_spool.pending(10) == ([bad] if quarantine_fails else [])
            assert any(
                record.exc_info and record.exc_info[0] is TypeError and bad.name in record.getMessage()
                for record in logs.records
            )
