"""Periodic tick outcomes keep health rows aligned with observed work."""

import datetime as dt
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.test import TestCase

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models.known_issue import KnownIssue
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.tick import TickReport
from teatree.loops.tick_outcome import periodic_tick_is_silent
from tests._db_failure import LOCK_TIMEOUT_MESSAGE, SERVER_SHUTTING_DOWN, database_failure


class PeriodicTickOutcomeTests(TestCase):
    def setUp(self) -> None:
        KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint="loop-silent:news",
                severity=KnownIssue.Severity.WARNING,
                kind="loop_silent",
                summary="previous silence",
            )
        )

    def test_queued_task_resolves_previous_silence(self) -> None:
        report = TickReport(
            started_at=dt.datetime.now(dt.UTC),
            signals=[ScanSignal(kind="scanning_news.queued", summary="queued", payload={"task_id": 9})],
        )

        assert periodic_tick_is_silent("news", jobs_built=True, report=report) is False
        assert KnownIssue.objects.get(fingerprint="loop-silent:news").resolved_at is not None

    def test_named_hold_resolves_previous_silence(self) -> None:
        report = TickReport(
            started_at=dt.datetime.now(dt.UTC),
            signals=[ScanSignal(kind="scanning_news.held", summary="held", payload={"reason": "machine HALT"})],
        )

        assert periodic_tick_is_silent("news", jobs_built=True, report=report) is False
        assert KnownIssue.objects.get(fingerprint="loop-silent:news").resolved_at is not None

    def test_scan_error_keeps_previous_silence_open(self) -> None:
        report = TickReport(started_at=dt.datetime.now(dt.UTC), errors={"scanning_news": "forge unavailable"})

        assert periodic_tick_is_silent("news", jobs_built=True, report=report) is False
        assert KnownIssue.objects.open().filter(fingerprint="loop-silent:news").exists()


class AdvisoryHealthWriteTests(TestCase):
    def _report(self, *signals: ScanSignal) -> TickReport:
        return TickReport(started_at=dt.datetime.now(dt.UTC), signals=list(signals))

    def test_a_locked_health_write_never_aborts_the_outcome_verdict(self) -> None:
        queued = ScanSignal(kind="scanning_news.queued", summary="queued", payload={"task_id": 9})
        held = ScanSignal(kind="scanning_news.held", summary="held", payload={"reason": "machine HALT"})
        paths = (
            ("queued resolve", "resolve_fingerprint", self._report(queued), False),
            ("named hold resolve", "resolve_fingerprint", self._report(held), False),
            ("silent record", "record_reactive", self._report(), True),
        )

        for name, write, report, silent in paths:
            with (
                self.subTest(path=name),
                patch.object(KnownIssue.objects, write, side_effect=database_failure()),
                self.assertLogs("teatree.core.modelkit.db_retry", level="WARNING") as logs,
            ):
                assert periodic_tick_is_silent("news", jobs_built=True, report=report) is silent
                assert any("loop-silent:news" in line and LOCK_TIMEOUT_MESSAGE in line for line in logs.output)

    def test_a_non_lock_database_error_still_propagates(self) -> None:
        with (
            patch.object(
                KnownIssue.objects,
                "record_reactive",
                side_effect=database_failure(
                    SERVER_SHUTTING_DOWN, "terminating connection due to administrator command"
                ),
            ),
            pytest.raises(OperationalError, match="terminating connection"),
        ):
            periodic_tick_is_silent("news", jobs_built=True, report=self._report())
