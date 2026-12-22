"""The owner-DM sweep duty of housekeeping — its two-hour gate, look-back, live thread read and silence."""

import datetime as dt
from unittest import mock

import pytest
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import DeferredQuestion
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.dm_sweep import DM_SWEEP_PERIOD, DmSweepScanner, dm_sweep_due
from tests._owner_channel import OWNER_DECISION

CHANNEL = "D0OWNER"
TS = "1779990001.000001"
EVEN_HOUR = dt.datetime(2026, 11, 30, 10, 5, tzinfo=dt.UTC)
ODD_HOUR = dt.datetime(2026, 11, 30, 11, 5, tzinfo=dt.UTC)


def _thread(text: str = "Ship it?", *, age: dt.timedelta = dt.timedelta(minutes=5)) -> DeferredQuestion:
    row = DeferredQuestion.record(text, slack_channel=CHANNEL, slack_ts=TS, **OWNER_DECISION)
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - age)
    row.refresh_from_db()
    return row


def _scan_at(when: dt.datetime) -> list:
    with mock.patch("teatree.loop.scanners.dm_sweep.timezone.now", return_value=when):
        return DmSweepScanner().scan()


@pytest.mark.parametrize(("when", "due"), [(EVEN_HOUR, True), (ODD_HOUR, False)])
def test_the_sweep_runs_on_even_utc_hours_only(when: dt.datetime, *, due: bool) -> None:
    assert dm_sweep_due(when) is due


class TestTheTwoHourGate(TestCase):
    def test_an_odd_hour_tick_does_not_sweep(self) -> None:
        with mock.patch("teatree.core.owner_dm_sweep.run_sweep") as sweep:
            assert _scan_at(ODD_HOUR) == []
        sweep.assert_not_called()

    def test_an_even_hour_tick_looks_back_over_the_two_hours_since_the_previous_pass(self) -> None:
        with mock.patch("teatree.core.owner_dm_sweep.run_sweep") as sweep:
            sweep.return_value.silent = True
            _scan_at(EVEN_HOUR)
        assert sweep.call_args.kwargs["since"] == EVEN_HOUR - DM_SWEEP_PERIOD


class TestSilenceWhenNothingToDo(TestCase):
    def test_an_empty_queue_emits_no_signal(self) -> None:
        assert _scan_at(EVEN_HOUR) == []

    def test_a_pass_that_resolves_nothing_emits_no_signal(self) -> None:
        _thread()
        assert _scan_at(EVEN_HOUR) == []


class TestScanIsResilient(TestCase):
    def test_unmigrated_tables_are_skipped_not_crashed(self) -> None:
        with mock.patch("teatree.core.owner_dm_sweep.run_sweep", side_effect=OperationalError("no such table")):
            assert _scan_at(EVEN_HOUR) == []

    def test_an_unexpected_sweep_failure_reaches_the_tick_error_surface(self) -> None:
        with (
            mock.patch("teatree.loop.scanners.dm_sweep.timezone.now", return_value=EVEN_HOUR),
            mock.patch("teatree.core.owner_dm_sweep.run_sweep", side_effect=RuntimeError("boom")),
        ):
            _, signals, error = _run_job(_ScannerJob(scanner=DmSweepScanner(), overlay=""))
        assert (signals, error) == ([], "RuntimeError: boom")
