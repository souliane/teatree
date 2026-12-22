from dataclasses import replace
from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models import KnownIssue, ScannerFault


def writes(queries: CaptureQueriesContext) -> int:
    return sum(row["sql"].startswith(("INSERT", "UPDATE")) for row in queries)


class TestFaultWriteVolume(TestCase):
    def test_identical_scanner_faults_refresh_after_five_minutes(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            for _ in range(10):
                ScannerFault.objects.record_failure("scanner", "Timeout", "same failure")
        assert writes(queries) == 1
        ScannerFault.objects.filter(scanner="scanner").update(last_failed_at=timezone.now() - timedelta(seconds=300))
        with CaptureQueriesContext(connection) as queries:
            ScannerFault.objects.record_failure("scanner", "Timeout", "same failure")
        assert writes(queries) == 1

    def test_healed_or_changed_scanner_failure_is_written_immediately(self) -> None:
        ScannerFault.objects.record_failure("scanner", "Timeout", "first failure")
        ScannerFault.objects.record_failure("scanner", "ValueError", "changed failure")
        assert ScannerFault.objects.get(scanner="scanner").error_class == "ValueError"
        ScannerFault.objects.heal("scanner")
        ScannerFault.objects.record_failure("scanner", "ValueError", "again")
        assert ScannerFault.objects.get(scanner="scanner").healed_at is None

    def test_known_issue_preserves_dismissal_and_refreshes_changes_and_age(self) -> None:
        signal = HealthSignal("fault-volume", "warning", "same failure")
        row = KnownIssue.objects.record_signal(signal)
        with CaptureQueriesContext(connection) as queries:
            KnownIssue.objects.record_signal(signal)
        assert writes(queries) == 0
        with CaptureQueriesContext(connection) as queries:
            KnownIssue.objects.record_signal(replace(signal, summary="changed"))
        assert writes(queries) == 1
        KnownIssue.objects.filter(pk=row.pk).update(last_seen=timezone.now() - timedelta(seconds=60))
        with CaptureQueriesContext(connection) as queries:
            KnownIssue.objects.record_signal(replace(signal, summary="changed"))
        assert writes(queries) == 1
        KnownIssue.objects.filter(pk=row.pk).update(dismissed_at=timezone.now())
        KnownIssue.objects.record_signal(signal)
        row.refresh_from_db()
        assert row.dismissed_at is not None
