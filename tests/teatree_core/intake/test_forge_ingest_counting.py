"""IngestCounters: a burst of unauthenticated requests costs at most one counter write per kind per window."""

from datetime import UTC, datetime
from unittest.mock import patch

from django.test import TestCase, override_settings

from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS, IngestCounters, count_ingest
from teatree.core.models import ForgeIngestCounter, IncomingEvent
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest_response
from tests._db_failure import database_failure
from tests._incoming_event_handlers import STUB_ACTION, STUB_EVENT, registered

NOW = datetime(2026, 10, 31, 12, 0, 30, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


def totals() -> dict[str, int]:
    return dict(ForgeIngestCounter.objects.values_list("kind", "count"))


class CountingTestCase(TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        INGEST_COUNTERS.reset(now=self.clock)
        self.addCleanup(INGEST_COUNTERS.reset)


class TestFlushing(CountingTestCase):
    def test_the_first_event_of_a_kind_is_written_at_once(self) -> None:
        count_ingest("gitlab:received")

        assert totals() == {"gitlab:received": 1}

    def test_a_thousand_events_inside_one_window_write_one_row_holding_the_first_count_only(self) -> None:
        for _ in range(1000):
            count_ingest("gitlab:refused:401")

        assert ForgeIngestCounter.objects.count() == 1
        assert totals() == {"gitlab:refused:401": 1}

    def test_the_first_event_after_the_window_writes_everything_buffered_in_one_row(self) -> None:
        for _ in range(1000):
            count_ingest("gitlab:refused:401")
        self.clock.seconds = 60.0

        with patch("django.utils.timezone.now", return_value=datetime(2026, 10, 31, 12, 1, 30, tzinfo=UTC)):
            count_ingest("gitlab:refused:401")

        rows = ForgeIngestCounter.objects.order_by("window_start")
        assert [(row.window_start.minute, row.count) for row in rows] == [(0, 1), (1, 1000)]

    def test_each_kind_has_its_own_clock(self) -> None:
        count_ingest("gitlab:received")
        self.clock.seconds = 59.0
        count_ingest("gitlab:duplicate")
        count_ingest("gitlab:received")

        assert totals() == {"gitlab:received": 1, "gitlab:duplicate": 1}

    def test_an_event_that_may_not_flush_is_buffered_until_one_that_may(self) -> None:
        count_ingest("gitlab:refused:503", may_flush=False)
        assert totals() == {}

        count_ingest("gitlab:refused:503")

        assert totals() == {"gitlab:refused:503": 2}


class TestLockedDatabase(CountingTestCase):
    def test_a_locked_database_keeps_the_counts_for_the_next_window(self) -> None:
        with patch.object(ForgeIngestCounter.objects, "add", side_effect=database_failure()) as locked:
            count_ingest("gitlab:received")
            count_ingest("gitlab:received")
            assert locked.call_count == 1
        assert totals() == {}

        self.clock.seconds = 60.0
        count_ingest("gitlab:received")

        assert totals() == {"gitlab:received": 3}

    def test_a_flush_failure_never_reaches_the_caller(self) -> None:
        with patch.object(ForgeIngestCounter.objects, "add", side_effect=database_failure()):
            count_ingest("gitlab:received")


class TestIndependentInstances(TestCase):
    def test_an_instance_keeps_its_own_buffers(self) -> None:
        first, second = IngestCounters(now=Clock()), IngestCounters(now=Clock())

        with patch("django.utils.timezone.now", return_value=NOW):
            first.record("gitlab:received")
            first.record("gitlab:received")
            second.record("gitlab:received")

        assert totals() == {"gitlab:received": 2}


@override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class TestAtIngestResponse(CountingTestCase):
    def test_a_delivery_counts_as_received_and_a_retry_as_received_and_duplicate(self) -> None:
        def deliver() -> None:
            ingest_response(
                gitlab_ingestion_record(
                    {"object_kind": STUB_EVENT, "object_attributes": {"action": STUB_ACTION}},
                    delivery_id="d-1",
                    event_header="",
                    origin=IncomingEvent.Origin.WEBHOOK,
                    occurred_at=None,
                )
            )

        with registered():
            deliver()
            deliver()
            self.clock.seconds = 60.0
            with patch("django.utils.timezone.now", return_value=datetime(2026, 10, 31, 12, 5, 30, tzinfo=UTC)):
                deliver()

        assert totals_by_kind() == {"gitlab:received": 3, "gitlab:duplicate": 2}


def totals_by_kind() -> dict[str, int]:
    out: dict[str, int] = {}
    for kind, count in ForgeIngestCounter.objects.values_list("kind", "count"):
        out[kind] = out.get(kind, 0) + count
    return out
