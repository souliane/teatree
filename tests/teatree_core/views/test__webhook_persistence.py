"""views._webhook_persistence: provenance is stamped at the single ingestion chokepoint.

Every inbound flow funnels through ``persist_incoming_event``, so the trust provenance
is classified once here from ``(source, actor)`` — an admin's registered handle → ``owner``,
everyone else → the fail-closed ``public``.
"""

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import DataError, IntegrityError, InterfaceError, OperationalError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from teatree.core.models import IncomingEvent
from teatree.core.models.provenance import Provenance
from teatree.core.views import _webhook_persistence, _webhook_spool
from teatree.core.views._webhook_persistence import (
    IngestionRecord,
    IngestOutcome,
    drain_spool,
    ingest,
    ingest_response,
    persist_incoming_event,
)
from teatree.loops.apps import wake_loop_now
from tests._db_failure import database_failure
from tests._registered_person import registered


@dataclass
class RecordingDispatch:
    handled: bool = True
    wake_error: Exception | None = None
    woken: list[int] = field(default_factory=list)

    def handles(self, record: IngestionRecord) -> bool:
        return self.handled

    def wake(self, event_pk: int) -> None:
        if self.wake_error is not None:
            raise self.wake_error
        self.woken.append(event_pk)


def dispatching(dispatch: RecordingDispatch):
    return patch.object(_webhook_persistence._INGEST, "dispatch", dispatch)


def _record(key: str = "slack:h1", **fields: object) -> IngestionRecord:
    defaults: dict[str, object] = {
        "source": "slack",
        "idempotency_key": key,
        "event_name": "message",
        "action": "posted",
        "origin": "webhook",
        "body": "approved",
        "payload_json": {"text": "approved"},
        "settled": True,
    }
    return IngestionRecord(**(defaults | fields))


class TestProvenanceStamping(TestCase):
    def test_an_unknown_actor_is_stamped_public(self) -> None:
        assert persist_incoming_event(
            IngestionRecord(source="slack", idempotency_key="slack:p1", actor="stranger", body="hi")
        )
        event = IncomingEvent.objects.get(idempotency_key="slack:p1")
        assert event.provenance == Provenance.PUBLIC

    def test_a_slack_message_from_an_admin_registered_only_as_a_person_is_stamped_owner(self) -> None:
        registered("gitlab:the.owner", "slack:U0THEOWNER")
        assert persist_incoming_event(
            IngestionRecord(source="slack", idempotency_key="slack:p2", actor="U0THEOWNER", body="hi")
        )
        event = IncomingEvent.objects.get(idempotency_key="slack:p2")
        assert event.provenance == Provenance.OWNER

    def test_a_duplicate_insert_is_suppressed(self) -> None:
        record = IngestionRecord(source="slack", idempotency_key="slack:p3", actor="x", body="hi")
        assert persist_incoming_event(record) is True
        assert persist_incoming_event(record) is False


class TestDeadLetteringAtIngestion(TestCase):
    def test_a_record_with_a_dead_letter_reason_is_stored_already_dead_lettered(self) -> None:
        record = IngestionRecord(source="slack", idempotency_key="slack:pubsub:m1", dead_letter_reason="no webhook-id")

        assert persist_incoming_event(record)

        event = IncomingEvent.objects.get(idempotency_key="slack:pubsub:m1")
        assert event.dead_lettered_at is not None
        assert event.last_error == "no webhook-id"
        assert event.processed_at is None
        assert not IncomingEvent.objects.unprocessed().exists()

    def test_a_record_without_a_reason_is_an_ordinary_unprocessed_event(self) -> None:
        persist_incoming_event(IngestionRecord(source="slack", idempotency_key="slack:ok", body="push"))

        event = IncomingEvent.objects.get(idempotency_key="slack:ok")
        assert event.dead_lettered_at is None
        assert event.last_error == ""
        assert IncomingEvent.objects.unprocessed().count() == 1


class TestSettledAtIngestion(TestCase):
    def test_pending_row_keeps_payload(self) -> None:
        ingest(
            IngestionRecord(source="slack", idempotency_key="slack:pending", body="retry", payload_json={"retry": 1})
        )

        row = IncomingEvent.objects.get(idempotency_key="slack:pending")
        assert (row.body, row.payload_json) == ("retry", {"retry": 1})

    def test_dead_lettered_row_keeps_payload_even_when_settled(self) -> None:
        ingest(
            IngestionRecord(
                source="gitlab",
                idempotency_key="gitlab:pubsub:poison",
                body="raw",
                payload_json={"data": "raw"},
                dead_letter_reason="message data is not JSON",
                settled=True,
            )
        )

        row = IncomingEvent.objects.get(idempotency_key="gitlab:pubsub:poison")
        assert (row.body, row.payload_json) == ("raw", {"data": "raw"})

    def test_ingest_duplicate_outcome(self) -> None:
        record = IngestionRecord(source="slack", idempotency_key="slack:once", settled=True)

        assert ingest(record) is IngestOutcome.NEW
        assert ingest(record) is IngestOutcome.DUPLICATE
        assert IncomingEvent.objects.count() == 1

    def test_a_settled_record_is_stored_processed_and_never_waits_for_a_drain(self) -> None:
        persist_incoming_event(IngestionRecord(source="slack", idempotency_key="slack:s1", settled=True))

        event = IncomingEvent.objects.get(idempotency_key="slack:s1")
        assert event.processed_at is not None
        assert event.dead_lettered_at is None
        assert not IncomingEvent.objects.unprocessed().exists()

    def test_a_record_not_marked_settled_is_left_unprocessed(self) -> None:
        persist_incoming_event(IngestionRecord(source="slack", idempotency_key="slack:s2"))

        assert IncomingEvent.objects.get(idempotency_key="slack:s2").processed_at is None


class TestHandledRecords(TestCase):
    def test_a_handled_record_is_stored_unsettled_with_its_payload_and_woken_after_commit(self) -> None:
        dispatch = RecordingDispatch()
        with dispatching(dispatch), self.captureOnCommitCallbacks() as callbacks:
            assert ingest(_record()) is IngestOutcome.NEW
            assert dispatch.woken == []

        row = IncomingEvent.objects.get()
        assert row.processed_at is None
        assert (row.body, row.payload_json) == ("approved", {"text": "approved"})
        for callback in callbacks:
            callback()
        assert dispatch.woken == [row.pk]

    def test_a_dead_lettered_record_is_never_handled(self) -> None:
        dispatch = RecordingDispatch()
        with dispatching(dispatch), self.captureOnCommitCallbacks(execute=True):
            ingest(_record(dead_letter_reason="message data is not JSON"))

        row = IncomingEvent.objects.get()
        assert row.dead_lettered_at is not None
        assert dispatch.woken == []

    def test_a_failing_wake_still_stores_the_row_pending_and_says_so(self) -> None:
        dispatch = RecordingDispatch(wake_error=RuntimeError("queue down"))
        with (
            self.assertLogs(_webhook_persistence.logger, level=logging.WARNING) as logs,
            dispatching(dispatch),
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert ingest(_record()) is IngestOutcome.NEW

        assert IncomingEvent.objects.get().processed_at is None
        assert any("not enqueued" in line for line in logs.output)

    def test_relay_and_poll_rows_are_not_subject_to_the_replay_window(self) -> None:
        dispatch = RecordingDispatch()
        stale = timezone.now() - timedelta(days=30)
        with dispatching(dispatch), self.captureOnCommitCallbacks(execute=True):
            for origin in ("relay", "poll"):
                ingest(_record(f"slack:{origin}", origin=origin, occurred_at=stale))

        assert IncomingEvent.objects.filter(processed_at__isnull=True).count() == 2
        assert len(dispatch.woken) == 2


class TestASignedDeliveryOutranksAPollOfTheSameChange(TestCase):
    def polled(self) -> IngestionRecord:
        return _record("github:change-1", source="github", origin="poll", actor="", signer="")

    def signed(self) -> IngestionRecord:
        return _record("github:change-1", source="github", origin="webhook", actor="example-person", signer="hook-1")

    def test_a_signed_delivery_after_a_poll_takes_the_row_and_is_handled_again(self) -> None:
        dispatch = RecordingDispatch()
        with dispatching(dispatch), self.captureOnCommitCallbacks(execute=True):
            ingest(self.polled())
        IncomingEvent.objects.get().mark_processed(IncomingEvent.Outcome.HANDLED)

        with dispatching(dispatch), self.captureOnCommitCallbacks(execute=True):
            assert ingest(self.signed()) is IngestOutcome.NEW

        row = IncomingEvent.objects.get()
        assert (row.origin, row.actor, row.signer, row.processed_at, row.outcome) == (
            "webhook",
            "example-person",
            "hook-1",
            None,
            "",
        )
        assert row.payload_json == {"text": "approved"}
        assert dispatch.woken == [row.pk, row.pk]

    def test_a_poll_after_a_signed_delivery_leaves_the_signed_row(self) -> None:
        ingest(self.signed())

        assert ingest(self.polled()) is IngestOutcome.DUPLICATE
        row = IncomingEvent.objects.get()
        assert (row.origin, row.actor, row.signer) == ("webhook", "example-person", "hook-1")

    def test_a_second_signed_delivery_of_one_change_takes_nothing_over(self) -> None:
        ingest(self.signed())

        assert (
            ingest(_record("github:change-1", source="github", origin="relay", actor="other"))
            is IngestOutcome.DUPLICATE
        )
        assert IncomingEvent.objects.get().actor == "example-person"


LOCKED = database_failure()
DISK_FULL = database_failure("53100", "could not extend file: No space left on device")


class SpoolCase(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory(prefix="t3-spool-")
        self.addCleanup(directory.cleanup)
        self.spool = Path(directory.name) / "spool"
        self.enterContext(override_settings(WEBHOOK_SPOOL_DIR=str(self.spool)))

    def queued(self) -> list[Path]:
        return _webhook_spool.pending(100)


class TestSpoolingALockedDelivery(SpoolCase):
    def test_a_locked_db_spools_the_verified_record_and_answers_202(self) -> None:
        with (
            patch.object(_webhook_persistence, "ingest", side_effect=LOCKED),
            self.assertLogs(_webhook_persistence.logger, level="WARNING") as logs,
        ):
            response = ingest_response(_record("slack:d-1"))

        assert response.status_code == 202
        assert len(self.queued()) == 1
        assert any("slack:d-1" in line for line in logs.output)
        assert IncomingEvent.objects.count() == 0

    def test_a_duplicate_delivery_during_the_lock_keeps_one_spool_file(self) -> None:
        with patch.object(_webhook_persistence, "ingest", side_effect=LOCKED):
            first = ingest_response(_record("slack:d-1"))
            second = ingest_response(_record("slack:d-1"))

        assert (first.status_code, second.status_code) == (202, 202)
        assert len(self.queued()) == 1

    def test_an_unwritable_spool_answers_503_and_names_the_dropped_delivery(self) -> None:
        with (
            patch.object(_webhook_persistence, "ingest", side_effect=LOCKED),
            patch.object(_webhook_spool, "spool", return_value=False),
            self.assertLogs(_webhook_persistence.logger, level="ERROR") as logs,
        ):
            response = ingest_response(_record("slack:d-1"))

        assert response.status_code == 503
        assert any("slack:d-1" in line for line in logs.output)

    def test_another_database_error_is_not_spooled(self) -> None:
        with (
            patch.object(_webhook_persistence, "ingest", side_effect=DISK_FULL),
            pytest.raises(OperationalError, match="could not extend file"),
        ):
            ingest_response(_record("slack:d-1"))

        assert self.queued() == []

    def test_the_spooled_record_round_trips_every_field(self) -> None:
        moment = timezone.now() - timedelta(minutes=3)
        record = _record("slack:d-1", occurred_at=moment, signer="integration-1", repo_key="repository-9")
        with patch.object(_webhook_persistence, "ingest", side_effect=LOCKED):
            ingest_response(record)

        assert drain_spool() == 1
        event = IncomingEvent.objects.get(idempotency_key="slack:d-1")
        assert (event.occurred_at, event.signer, event.repo_key, event.payload_json) == (
            moment,
            "integration-1",
            "repository-9",
            {"text": "approved"},
        )


class TestDrainingTheSpool(SpoolCase):
    def spool_record(self, key: str, **fields: object) -> None:
        with patch.object(_webhook_persistence, "ingest", side_effect=LOCKED):
            ingest_response(_record(key, **fields))

    def test_a_spooled_record_is_ingested_once_and_its_file_removed(self) -> None:
        self.spool_record("slack:d-1")

        assert drain_spool() == 1
        assert drain_spool() == 0
        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").count() == 1
        assert self.queued() == []

    def test_acknowledged_retry_recovers_an_unreadable_or_unusable_queued_delivery(self) -> None:
        for index, damaged in enumerate((b"{", b'{"source":"slack"}', b'{"source":"slack","idempotency_key":"other"}')):
            with self.subTest(damaged=damaged):
                key = f"slack:retry-{index}"
                self.spool_record(key)
                [queued] = self.queued()
                queued.write_bytes(damaged)
                with patch.object(_webhook_persistence, "ingest", side_effect=LOCKED):
                    assert ingest_response(_record(key)).status_code == 202

                assert drain_spool() == 1
                assert IncomingEvent.objects.filter(idempotency_key=key).count() == 1
                assert (self.spool / "quarantine" / queued.name).read_bytes() == damaged
        assert drain_spool() == 0

    def test_a_drain_cannot_record_a_different_delivery_from_a_damaged_file(self) -> None:
        self.spool_record("slack:expected")
        [queued] = self.queued()
        self.spool_record("slack:other")
        [other] = set(self.queued()) - {queued}
        other.replace(queued)

        assert drain_spool() == 0
        assert IncomingEvent.objects.count() == 0
        assert (self.spool / "quarantine" / queued.name).is_file()

    def test_a_stale_ingestion_failure_leaves_the_replacement_queued(self) -> None:
        key = "slack:retry"
        self.spool_record(key)
        [queued] = self.queued()

        def reject_original(record: IngestionRecord) -> IngestOutcome:
            queued.rename(self.spool / "retired")
            self.spool_record(key, body="replacement")
            raise ValueError(record.body)

        with patch.object(_webhook_persistence, "ingest", side_effect=reject_original):
            assert drain_spool() == 0

        assert drain_spool() == 1
        assert IncomingEvent.objects.get(idempotency_key=key).body == "replacement"

    def test_a_record_already_ingested_by_a_redelivery_is_dropped_without_a_second_row(self) -> None:
        self.spool_record("slack:d-1")
        assert persist_incoming_event(_record("slack:d-1"))

        assert drain_spool() == 1
        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").count() == 1
        assert self.queued() == []

    def test_a_still_locked_db_keeps_every_file_for_the_next_tick(self) -> None:
        self.spool_record("slack:d-1")
        self.spool_record("slack:d-2")

        with patch.object(_webhook_persistence, "ingest", side_effect=LOCKED):
            assert drain_spool() == 0

        assert len(self.queued()) == 2
        assert drain_spool() == 2

    def test_an_unreadable_file_is_quarantined_and_the_others_still_drain(self) -> None:
        self.spool_record("slack:d-1")
        self.spool.mkdir(parents=True, exist_ok=True)
        (self.spool / "broken.json").write_text("{not json")

        assert drain_spool() == 1
        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").exists()
        assert (self.spool / "quarantine" / "broken.json").exists()
        assert self.queued() == []

    def test_a_file_another_drainer_took_first_is_skipped_and_the_others_still_drain(self) -> None:
        self.spool_record("slack:d-1")
        taken = self.spool / ("0" * 64 + ".json")

        with (
            patch.object(_webhook_spool, "pending", return_value=[taken, *self.queued()]),
            self.assertNoLogs(_webhook_persistence.logger, level="WARNING"),
        ):
            assert drain_spool() == 1

        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").exists()
        assert not (self.spool / "quarantine").exists()

    def test_a_transient_read_error_keeps_the_file_for_the_next_tick(self) -> None:
        self.spool_record("slack:d-1")

        with (
            patch.object(_webhook_spool, "load", side_effect=PermissionError("read-only volume")),
            self.assertLogs(_webhook_persistence.logger, level="ERROR") as logs,
        ):
            assert drain_spool() == 0

        assert any("d-1" in line or ".json" in line for line in logs.output)
        assert len(self.queued()) == 1
        assert not (self.spool / "quarantine").exists()
        assert drain_spool() == 1
        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").count() == 1

    def test_a_file_that_cannot_be_quarantined_does_not_abort_the_tick(self) -> None:
        self.spool_record("slack:d-1")
        (self.spool / "broken.json").write_text("{not json")

        with patch.object(Path, "replace", side_effect=PermissionError("read-only volume")):
            assert drain_spool() == 1

        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").exists()

    def test_a_record_whose_file_cannot_be_removed_is_not_counted_as_drained(self) -> None:
        self.spool_record("slack:d-1")

        with patch.object(Path, "unlink", side_effect=PermissionError("read-only volume")):
            assert drain_spool() == 0

        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").count() == 1
        assert len(self.queued()) == 1
        assert drain_spool() == 1
        assert IncomingEvent.objects.filter(idempotency_key="slack:d-1").count() == 1

    def test_a_record_with_an_unknown_field_is_quarantined(self) -> None:
        self.spool.mkdir(parents=True, exist_ok=True)
        (self.spool / "future.json").write_text('{"source": "slack", "idempotency_key": "slack:x", "extra": 1}')

        assert drain_spool() == 0
        assert (self.spool / "quarantine" / "future.json").exists()

    def test_an_error_about_one_record_quarantines_it_and_the_other_files_drain(self) -> None:
        for index, error in enumerate((ValueError("bad"), TypeError("bad"), IntegrityError("bad"), DataError("bad"))):
            with self.subTest(error=type(error).__name__):
                bad_key, good_key = f"slack:bad-{index}", f"slack:good-{index}"
                self.spool_record(bad_key)
                [bad] = self.queued()
                contents = bad.read_bytes()
                os.utime(bad, (0, 0))
                self.spool_record(good_key)

                def fail_bad_record(
                    record: IngestionRecord, bad_key: str = bad_key, error: Exception = error
                ) -> IngestOutcome:
                    if record.idempotency_key == bad_key:
                        raise error
                    return ingest(record)

                with (
                    patch.object(_webhook_persistence, "ingest", side_effect=fail_bad_record),
                    self.assertLogs(_webhook_persistence.logger, level="ERROR") as logs,
                ):
                    assert drain_spool() == 1

                assert IncomingEvent.objects.filter(idempotency_key=good_key).count() == 1
                assert not IncomingEvent.objects.filter(idempotency_key=bad_key).exists()
                assert (self.spool / "quarantine" / bad.name).read_bytes() == contents
                assert self.queued() == []
                assert any(bad.name in line and "quarantined" in line for line in logs.output)

    def test_a_non_lock_database_error_surfaces_and_keeps_the_file(self) -> None:
        self.spool_record("slack:d-1")

        with (
            patch.object(_webhook_persistence, "ingest", side_effect=DISK_FULL),
            pytest.raises(OperationalError, match="could not extend file"),
        ):
            drain_spool()

        assert len(self.queued()) == 1
        assert not (self.spool / "quarantine").exists()

    def test_a_systemic_error_on_every_record_moves_nothing_and_keeps_every_file(self) -> None:
        for index in range(3):
            self.spool_record(f"slack:d-{index}")
        before = {path.name: path.read_bytes() for path in self.queued()}
        systemic = (
            DISK_FULL,
            database_failure("XX001", "invalid page in block 3 of relation base/16384/2619"),
            database_failure("25006", "cannot execute INSERT in a read-only transaction"),
            InterfaceError("connection already closed"),
            RuntimeError("an unexpected failure inside ingest"),
        )

        for error in systemic:
            with (
                self.subTest(error=str(error)),
                patch.object(_webhook_persistence, "ingest", side_effect=error),
                pytest.raises(type(error), match=str(error)),
            ):
                drain_spool()

            assert {path.name: path.read_bytes() for path in self.queued()} == before
            assert not (self.spool / "quarantine").exists()
        assert IncomingEvent.objects.count() == 0
        assert drain_spool() == 3

    def test_the_limit_bounds_one_drain_and_the_rest_waits(self) -> None:
        for index in range(3):
            self.spool_record(f"slack:d-{index}")

        assert drain_spool(limit=2) == 2
        assert len(self.queued()) == 1

    def test_a_drained_record_wakes_its_handler_like_a_live_delivery(self) -> None:
        self.spool_record("slack:d-1", settled=False)
        dispatch = RecordingDispatch()

        with dispatching(dispatch), self.captureOnCommitCallbacks(execute=True):
            assert drain_spool() == 1

        assert len(dispatch.woken) == 1


class TestLoopWakeSeam(SimpleTestCase):
    def tearDown(self) -> None:
        _webhook_persistence._WAKE.clock = time.monotonic
        _webhook_persistence.set_loop_waker(wake_loop_now)

    def test_the_installed_waker_receives_the_loop_name(self) -> None:
        woken: list[str] = []
        _webhook_persistence.set_loop_waker(woken.append)

        _webhook_persistence.wake_loop("ship")

        assert woken == ["ship"]

    def test_a_process_with_no_waker_wakes_nothing_and_does_not_raise(self) -> None:
        _webhook_persistence.set_loop_waker(None)

        assert _webhook_persistence.wake_loop("ship") is None

    def test_the_loops_app_installs_the_timer_waker_at_ready(self) -> None:
        _webhook_persistence.set_loop_waker(None)

        apps.get_app_config("loops").ready()

        assert _webhook_persistence._WAKE.waker is wake_loop_now


class TestWakeFloor(SimpleTestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.woken: list[str] = []
        _webhook_persistence._WAKE.clock = lambda: self.now
        _webhook_persistence.set_loop_waker(self.woken.append)

    def tearDown(self) -> None:
        _webhook_persistence._WAKE.clock = time.monotonic
        _webhook_persistence.set_loop_waker(wake_loop_now)

    def test_a_second_wake_inside_the_floor_is_a_no_op(self) -> None:
        _webhook_persistence.wake_loop("ship")
        self.now += _webhook_persistence.MIN_WAKE_INTERVAL_SECONDS - 1

        _webhook_persistence.wake_loop("ship")

        assert self.woken == ["ship"]

    def test_a_wake_after_the_floor_goes_through(self) -> None:
        _webhook_persistence.wake_loop("ship")
        self.now += _webhook_persistence.MIN_WAKE_INTERVAL_SECONDS

        _webhook_persistence.wake_loop("ship")

        assert self.woken == ["ship", "ship"]

    def test_the_floor_is_kept_per_loop(self) -> None:
        _webhook_persistence.wake_loop("ship")

        _webhook_persistence.wake_loop("review")

        assert self.woken == ["ship", "review"]

    def test_a_burst_of_events_wakes_the_loop_once(self) -> None:
        for _ in range(50):
            _webhook_persistence.wake_loop("ship")

        assert self.woken == ["ship"]
