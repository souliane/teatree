import datetime as dt
import os
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.box_probe.forge_reach_record import (
    FAILING_AT_LEAST,
    READ_SPAN,
    ForgeReachRecord,
    RecordState,
    Sample,
    destination_key,
    record_directory,
)
from tests._forge_reach_kit import Reach, write_gitlab_outage, write_reach

_NOW = dt.datetime(2026, 10, 23, 11, 30, 40, tzinfo=dt.UTC)


def _minutes(count: int) -> dt.timedelta:
    return dt.timedelta(minutes=count)


def _read(directory: Path, *, span: dt.timedelta = READ_SPAN) -> ForgeReachRecord:
    return ForgeReachRecord.read(_NOW, directory=directory, span=span)


class TestTheStateOfTheRecord:
    def test_no_directory_is_absent_as_on_a_local_stack(self, tmp_path: Path) -> None:
        assert _read(tmp_path / "missing").state is RecordState.ABSENT

    def test_a_directory_the_probe_has_not_written_to_yet_is_absent(self, tmp_path: Path) -> None:
        assert _read(tmp_path).state is RecordState.ABSENT

    def test_a_sample_from_the_last_eleven_minutes_is_fresh(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(4)), now=_NOW)

        record = _read(tmp_path)

        assert (record.state, record.age_minutes(_NOW)) == (RecordState.FRESH, 4)

    def test_a_newest_sample_over_eleven_minutes_old_is_stale_and_says_how_old(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(12)), now=_NOW)
        write_reach(tmp_path, Reach(ago=_minutes(30)), now=_NOW)

        record = _read(tmp_path)

        assert (record.state, record.age_minutes(_NOW)) == (RecordState.STALE, 12)

    def test_a_probe_that_runs_every_five_minutes_is_not_stale_between_two_samples(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(10)), now=_NOW)

        assert _read(tmp_path).state is RecordState.FRESH

    def test_nothing_inside_the_span_is_stale_with_no_age(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(90)), now=_NOW)

        record = _read(tmp_path)

        assert (record.state, record.age_minutes(_NOW), record.samples) == (RecordState.STALE, None, ())

    def test_a_file_that_cannot_be_read_is_stale_and_names_the_cause(self, tmp_path: Path) -> None:
        (tmp_path / "vm-2026-10-23.jsonl").mkdir()

        record = _read(tmp_path)

        assert record.state is RecordState.STALE
        assert "IsADirectoryError" in record.problem


class TestEveryProbeThatHasWrittenMustStillBeWriting:
    def test_a_live_probe_does_not_keep_a_dead_one_looking_fresh(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(vantage="vm", ago=_minutes(1)), now=_NOW)
        write_reach(tmp_path, Reach(vantage="agents-bridge", ago=_minutes(12)), now=_NOW)

        record = _read(tmp_path)

        assert record.state is RecordState.STALE
        assert record.describe_age(_NOW) == "agents-bridge: newest sample is 12 minutes old"

    def test_a_probe_with_a_file_but_no_sample_in_the_span_is_named_too(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(vantage="vm", ago=_minutes(1)), now=_NOW)
        write_reach(tmp_path, Reach(vantage="agents-bridge", ago=_minutes(300)), now=_NOW)

        record = _read(tmp_path)

        assert record.state is RecordState.STALE
        assert record.describe_age(_NOW) == "agents-bridge: no sample in the last 60 minutes"

    def test_two_live_probes_are_fresh(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(vantage="vm", ago=_minutes(1)), now=_NOW)
        write_reach(tmp_path, Reach(vantage="agents-bridge", ago=_minutes(3)), now=_NOW)

        assert _read(tmp_path).state is RecordState.FRESH

    def test_a_directory_nobody_has_written_to_for_over_eleven_minutes_is_stale(self, tmp_path: Path) -> None:
        old = (_NOW - _minutes(42)).timestamp()
        os.utime(tmp_path, (old, old))

        record = _read(tmp_path)

        assert record.state is RecordState.STALE
        assert record.describe_age(_NOW) == "no sample has been written in the 42 minutes since the directory was made"


class TestWhatTheReaderSkips:
    def test_a_line_it_cannot_use_is_skipped_and_counted_and_the_good_lines_still_count(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(1)), now=_NOW)
        good = Sample.from_line((tmp_path / "vm-2026-10-23.jsonl").read_text(encoding="utf-8")).to_line()
        naive = good.replace("+00:00", "")
        extra = good[:-1] + ', "extra": 1}'
        with (tmp_path / "vm-2026-10-23.jsonl").open("a", encoding="utf-8") as record_file:
            record_file.write("\n".join(["not json", "[]", "{}", naive, extra]) + "\n")

        record = _read(tmp_path)

        assert (len(record.samples), record.skipped_lines) == (1, 5)

    def test_a_file_dated_before_the_span_is_not_opened(self, tmp_path: Path) -> None:
        (tmp_path / "vm-2026-01-01.jsonl").mkdir()
        write_reach(tmp_path, Reach(ago=_minutes(1)), now=_NOW)

        assert _read(tmp_path).state is RecordState.FRESH


class TestWhichDestinationsAreFailing:
    def test_three_failures_inside_fifteen_minutes_with_one_in_the_last_eleven_minutes_are_a_failing_destination(
        self, tmp_path: Path
    ) -> None:
        for minute in (1, 6, 14):
            write_reach(tmp_path, Reach(outcome="timeout", ago=_minutes(minute)), now=_NOW)
        write_reach(tmp_path, Reach(ago=_minutes(2)), now=_NOW)

        (failing,) = _read(tmp_path).failing(_NOW)

        assert (failing.destination, failing.families, failing.failed, failing.total) == (
            "gitlab.com:443",
            ("ipv4",),
            FAILING_AT_LEAST,
            4,
        )
        assert (failing.first.at, failing.latest.at) == (_NOW - _minutes(14), _NOW - _minutes(1))

    def test_a_failure_older_than_fifteen_minutes_is_not_counted(self, tmp_path: Path) -> None:
        for minute in (1, 2, 16):
            write_reach(tmp_path, Reach(outcome="timeout", ago=_minutes(minute)), now=_NOW)

        assert _read(tmp_path).failing(_NOW) == ()

    def test_failures_over_both_families_name_both_and_a_failing_destination_is_one_row_each(
        self, tmp_path: Path
    ) -> None:
        for minute in (1, 2, 3):
            write_reach(tmp_path, Reach(outcome="timeout", ago=_minutes(minute)), now=_NOW)
            write_reach(
                tmp_path, Reach(family="ipv6", outcome="unreachable", errno=101, ago=_minutes(minute)), now=_NOW
            )
            write_reach(tmp_path, Reach(host="slack.com", outcome="timeout", ago=_minutes(minute)), now=_NOW)

        assert [(item.destination, item.families) for item in _read(tmp_path).failing(_NOW)] == [
            ("gitlab.com:443", ("ipv4", "ipv6")),
            ("slack.com:443", ("ipv4",)),
        ]


class TestTheHourlyReport:
    def test_counts_per_hour_vantage_destination_and_family_with_the_flows_overall_and_at_the_failed_minutes(
        self, tmp_path: Path
    ) -> None:
        for minute, flows in ((1, 30), (2, 70), (3, 30)):
            write_reach(tmp_path, Reach(ago=_minutes(minute), flows=flows), now=_NOW)
        write_reach(tmp_path, Reach(outcome="timeout", ago=_minutes(5), flows=64), now=_NOW)
        write_reach(tmp_path, Reach(outcome="timeout", ago=_minutes(6), flows=58), now=_NOW)
        write_reach(tmp_path, Reach(family="ipv6", outcome="unrouted", errno=101, ago=_minutes(1)), now=_NOW)
        write_reach(tmp_path, Reach(vantage="agents-bridge", ago=_minutes(2)), now=_NOW)
        write_reach(tmp_path, Reach(ago=_minutes(80)), now=_NOW)

        rows = _read(tmp_path, span=dt.timedelta(hours=3)).hourly()

        assert [
            (row.hour.hour, row.vantage, row.family, row.outcomes, row.max_flows, row.failed_flows) for row in rows
        ] == [
            (10, "vm", "ipv4", (("ok", 1),), None, None),
            (11, "agents-bridge", "ipv4", (("ok", 1),), None, None),
            (11, "vm", "ipv4", (("ok", 3), ("timeout", 2)), 70, (58, 64)),
            (11, "vm", "ipv6", (("unrouted", 1),), None, None),
        ]


class TestTheDirectoryAndTheDestinationKey:
    def test_the_directory_defaults_to_the_probe_volume_and_follows_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("FACTORY_FORGE_REACH_DIR", raising=False)
        assert record_directory() == Path("/var/lib/factory-forge-reach")

        monkeypatch.setenv("FACTORY_FORGE_REACH_DIR", str(tmp_path))
        assert record_directory() == tmp_path

    def test_the_destination_is_the_lowercase_host_and_the_port(self) -> None:
        assert destination_key("GitLab.com", 443) == "gitlab.com:443"


class TestBoxForgeReach:
    def _report(self, directory: Path, *args: str) -> str:
        out = StringIO()
        with patch("django.utils.timezone.now", return_value=_NOW):
            call_command("box", "forge-reach", *args, f"--directory={directory}", stdout=out)
        return out.getvalue()

    def test_without_a_directory_it_reads_the_probe_volume_where_the_environment_does_not_name_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        write_gitlab_outage(tmp_path, minutes=3, now=_NOW)
        monkeypatch.delenv("FACTORY_FORGE_REACH_DIR", raising=False)
        out = StringIO()

        with (
            patch("django.utils.timezone.now", return_value=_NOW),
            patch("teatree.box_probe.forge_reach_record.DEFAULT_DIRECTORY", tmp_path),
        ):
            call_command("box", "forge-reach", stdout=out)

        assert f"forge-reach record {tmp_path}: fresh" in out.getvalue()

    def test_it_prints_the_state_and_one_row_per_hour_vantage_destination_and_family(self, tmp_path: Path) -> None:
        write_gitlab_outage(tmp_path, minutes=3, now=_NOW)

        report = self._report(tmp_path, "--hours=2")

        assert "fresh" in report
        assert "vm  gitlab.com:443  ipv4  timeout 3" in report
        assert "vm  gitlab.com:443  ipv6  unrouted 3" in report
        assert "flows" not in report

    def test_a_failing_hour_prints_the_flow_counts_the_probe_met_at_its_failed_minutes(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(flows=70, ago=_minutes(1)), now=_NOW)
        write_reach(tmp_path, Reach(outcome="timeout", flows=58, ago=_minutes(2)), now=_NOW)
        write_reach(tmp_path, Reach(outcome="timeout", flows=64, ago=_minutes(3)), now=_NOW)

        report = self._report(tmp_path, "--hours=2")

        assert "vm  gitlab.com:443  ipv4  ok 1  timeout 2  flows<=70  at failures 58..64" in report

    def test_a_record_that_is_not_there_says_so(self, tmp_path: Path) -> None:
        assert "absent" in self._report(tmp_path / "missing")

    def test_a_stale_record_is_named_with_its_age(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=_minutes(42)), now=_NOW)

        report = self._report(tmp_path)

        assert "stale" in report
        assert "42 minutes" in report


class TestHistoricalProbeRecords:
    def test_reading_at_an_instant_excludes_future_samples(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(ago=dt.timedelta()), now=_NOW)
        write_gitlab_outage(tmp_path, now=_NOW + _minutes(5))

        record = _read(tmp_path)

        assert record.failing(_NOW) == ()
        assert record.newest == _NOW

    def test_an_as_of_view_recomputes_freshness_without_later_samples(self, tmp_path: Path) -> None:
        write_gitlab_outage(tmp_path, now=_NOW)
        write_reach(tmp_path, Reach(ago=dt.timedelta()), now=_NOW + _minutes(36))

        historical = ForgeReachRecord.read(_NOW + _minutes(36), directory=tmp_path).as_of(_NOW)

        assert historical.state is RecordState.FRESH
        assert historical.newest == _NOW - _minutes(1)
        assert historical.silent == ()
        assert [(item.destination, item.failed) for item in historical.failing(_NOW)] == [("gitlab.com:443", 4)]

    def test_a_future_only_outage_does_not_count_in_an_as_of_view(self, tmp_path: Path) -> None:
        write_reach(tmp_path, Reach(), now=_NOW)
        write_gitlab_outage(tmp_path, now=_NOW + _minutes(5))

        historical = ForgeReachRecord.read(_NOW + _minutes(5), directory=tmp_path).as_of(_NOW)

        assert historical.failing(_NOW) == ()

    def test_an_unreadable_record_stays_unreadable_in_the_past(self, tmp_path: Path) -> None:
        (tmp_path / "vm-2026-10-23.jsonl").mkdir()
        record = _read(tmp_path)

        assert record.as_of(_NOW - _minutes(1)) == record

    def test_an_absent_record_stays_absent_in_the_past(self, tmp_path: Path) -> None:
        record = _read(tmp_path / "missing")

        assert record.as_of(_NOW - _minutes(1)) == record
