"""An INSERT that omits the day counter stores zero: a process running the model before the columns keeps working."""

import django.test

from teatree.core.models import KnownIssue
from tests.teatree_core._row_clone import clone_row_omitting


class TestTheDayCounterHasADatabaseDefault(django.test.TestCase):
    def test_an_insert_that_omits_the_counter_stores_zero_and_no_day(self) -> None:
        issue = KnownIssue.objects.create(fingerprint="cadence-held:phase", summary="held")

        clone_row_omitting(
            KnownIssue._meta.db_table, "day_count", issue.pk, replacing={"fingerprint": "cadence-held:other"}
        )

        clone = KnownIssue.objects.get(fingerprint="cadence-held:other")
        assert (clone.day_count, clone.counted_on) == (0, None)
