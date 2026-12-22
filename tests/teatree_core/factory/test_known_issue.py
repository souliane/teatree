"""The operational-health issue registry.

``KnownIssue`` is the durable, dedupe-keyed record of one thing the global
aggregator considers wrong. The manager owns the open predicate, the
signal-upsert, the auto-resolve rule, and the two operator verbs.
"""

from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.db.models import QuerySet

from teatree.core.factory.operational_health import HealthSignal
from teatree.core.models.known_issue import SUMMARY_CHARS, KnownIssue

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _signal(fingerprint: str, *, severity: str = KnownIssue.Severity.WARNING) -> HealthSignal:
    return HealthSignal(
        fingerprint=fingerprint,
        severity=severity,
        summary=f"summary for {fingerprint}",
        kind="stale_tick",
        overlay="teatree",
        evidence_url="https://example.test/evidence",
    )


class TestRecordSignal:
    def test_first_sighting_creates_open_auto_row(self) -> None:
        row = KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        assert row.fingerprint == "stale-tick:loop-a"
        assert row.source == KnownIssue.Source.AUTO
        assert row.evidence_url == "https://example.test/evidence"
        assert row.is_open
        assert KnownIssue.objects.open().count() == 1

    def test_repeat_sighting_updates_one_row_not_two(self) -> None:
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        first_seen = KnownIssue.objects.get(fingerprint="stale-tick:loop-a").first_seen
        updated = KnownIssue.objects.record_signal(
            HealthSignal(fingerprint="stale-tick:loop-a", severity=KnownIssue.Severity.CRITICAL, summary="worse now"),
        )
        assert KnownIssue.objects.count() == 1
        assert updated.severity == KnownIssue.Severity.CRITICAL
        assert updated.summary == "worse now"
        assert updated.first_seen == first_seen  # first_seen is sticky
        assert updated.last_seen >= first_seen

    def test_a_summary_past_the_column_is_cut_and_a_resighting_leaves_the_row_unchanged(self) -> None:
        long_signal = HealthSignal(
            fingerprint="stale-tick:loop-a",
            severity=KnownIssue.Severity.WARNING,
            summary="x" * (SUMMARY_CHARS + 50),
        )

        first = KnownIssue.objects.record_signal(long_signal)
        again = KnownIssue.objects.record_signal(long_signal)

        assert first.summary == "x" * SUMMARY_CHARS
        assert again.last_seen == first.last_seen

    def test_resighting_reopens_a_resolved_auto_row(self) -> None:
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        KnownIssue.objects.reconcile(set(), complete=True)  # signal gone -> auto-resolved
        assert KnownIssue.objects.open().count() == 0
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        assert KnownIssue.objects.open().count() == 1

    def test_resighting_does_not_reopen_a_dismissed_row(self) -> None:
        row = KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        KnownIssue.objects.dismiss(row.pk)
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        assert KnownIssue.objects.open().count() == 0


class TestRecordReactive:
    def test_a_failed_flip_leaves_no_auto_resolvable_row(self) -> None:
        with patch.object(QuerySet, "update", side_effect=DatabaseError("flip failed")), pytest.raises(DatabaseError):
            KnownIssue.objects.record_reactive(_signal("cadence-held:phase"))
        assert not KnownIssue.objects.filter(fingerprint="cadence-held:phase").exists()


class TestRecordReport:
    def test_a_dismissed_row_stays_dismissed_while_its_count_moves(self) -> None:
        row, _opened = KnownIssue.objects.record_report(_signal("cadence-held:phase"))
        KnownIssue.objects.dismiss(row.pk)

        KnownIssue.objects.record_report(_signal("cadence-held:phase"))
        row.refresh_from_db()

        assert row.dismissed_at is not None
        assert row.summary == "summary for cadence-held:phase (2 today)"

    def test_a_long_summary_is_cut_to_leave_room_for_the_count(self) -> None:
        long_signal = HealthSignal("cadence-held:phase", KnownIssue.Severity.ERROR, "x" * SUMMARY_CHARS)

        row, _opened = KnownIssue.objects.record_report(long_signal)

        assert len(row.summary) == SUMMARY_CHARS
        assert row.summary.endswith("x (1 today)")


class TestReconcile:
    def test_auto_resolves_row_whose_signal_cleared(self) -> None:
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-b"))
        resolved = KnownIssue.objects.reconcile({"stale-tick:loop-a"}, complete=True)
        assert resolved == 1
        assert set(KnownIssue.objects.open().values_list("fingerprint", flat=True)) == {"stale-tick:loop-a"}

    def test_an_incomplete_observation_resolves_nothing(self) -> None:
        """A source that could not be read reports the same absence as an all-clear."""
        KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        resolved = KnownIssue.objects.reconcile(set(), complete=False)
        assert resolved == 0
        assert set(KnownIssue.objects.open().values_list("fingerprint", flat=True)) == {"stale-tick:loop-a"}

    def test_never_resolves_a_manual_row(self) -> None:
        KnownIssue.objects.add_manual("operator note")
        KnownIssue.objects.reconcile(set(), complete=True)
        assert KnownIssue.objects.open().count() == 1


class TestOperatorVerbs:
    def test_add_manual_is_open_and_never_auto_resolves(self) -> None:
        row = KnownIssue.objects.add_manual("db snapshot is stale", severity=KnownIssue.Severity.CRITICAL)
        assert row.source == KnownIssue.Source.MANUAL
        assert row.auto_resolve is False
        assert row.severity == KnownIssue.Severity.CRITICAL
        assert row.is_open

    def test_dismiss_closes_an_open_issue(self) -> None:
        row = KnownIssue.objects.record_signal(_signal("stale-tick:loop-a"))
        assert KnownIssue.objects.dismiss(row.pk) is True
        assert KnownIssue.objects.open().count() == 0

    def test_dismiss_absent_returns_false(self) -> None:
        assert KnownIssue.objects.dismiss(9999) is False
