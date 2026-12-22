"""ForgeIngestCounter: one row per (window, kind), summed by upsert."""

from datetime import UTC, datetime, timedelta

from django.test import TestCase

from teatree.core.models import ForgeIngestCounter

WINDOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


class TestAdd(TestCase):
    def test_adding_twice_to_one_window_and_kind_sums_into_one_row(self) -> None:
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:received", count=3)
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:received", count=4)

        row = ForgeIngestCounter.objects.get()
        assert (row.window_start, row.kind, row.count) == (WINDOW, "github:received", 7)

    def test_another_kind_or_window_is_its_own_row(self) -> None:
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:received", count=1)
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:duplicate", count=1)
        ForgeIngestCounter.objects.add(window_start=WINDOW + timedelta(minutes=1), kind="github:received", count=1)

        assert ForgeIngestCounter.objects.count() == 3

    def test_counts_since_sums_each_kind_over_the_windows_in_range(self) -> None:
        ForgeIngestCounter.objects.add(window_start=WINDOW - timedelta(hours=30), kind="github:received", count=100)
        ForgeIngestCounter.objects.add(window_start=WINDOW - timedelta(hours=2), kind="github:received", count=2)
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:received", count=3)
        ForgeIngestCounter.objects.add(window_start=WINDOW, kind="github:refused:401", count=9)

        counts = ForgeIngestCounter.objects.counts_since(WINDOW - timedelta(hours=24))

        assert counts == {"github:received": 5, "github:refused:401": 9}
