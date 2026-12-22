"""Reading a ``--since`` argument, in each of the three forms someone types."""

import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from mcp.server.mcpserver.exceptions import ToolError

from teatree.notion_snapshot.timespec import TimeSpecError, resolve_instant
from teatree.seam_default.mcp_tools import notion_page_diff

# A Thursday, so a "tuesday" spec has to walk back two days rather than one.
THURSDAY = datetime(2026, 8, 13, 14, 30, tzinfo=UTC)


class TestAges:
    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("90m", THURSDAY - timedelta(minutes=90)),
            ("36h", THURSDAY - timedelta(hours=36)),
            ("2d", THURSDAY - timedelta(days=2)),
            ("3w", THURSDAY - timedelta(weeks=3)),
            ("2 d", THURSDAY - timedelta(days=2)),
            ("2D", THURSDAY - timedelta(days=2)),
        ],
    )
    def test_counts_back_from_now(self, spec: str, expected: datetime) -> None:
        assert resolve_instant(spec, now=THURSDAY) == expected


class TestWeekdays:
    def test_walks_back_to_the_most_recent_one(self) -> None:
        assert resolve_instant("tuesday 12:00", now=THURSDAY) == datetime(2026, 8, 11, 12, 0, tzinfo=UTC)

    def test_defaults_to_midnight_when_no_time_is_given(self) -> None:
        assert resolve_instant("Tuesday", now=THURSDAY) == datetime(2026, 8, 11, 0, 0, tzinfo=UTC)

    def test_reads_todays_weekday_as_earlier_today_when_that_moment_has_passed(self) -> None:
        assert resolve_instant("thursday 09:00", now=THURSDAY) == datetime(2026, 8, 13, 9, 0, tzinfo=UTC)

    def test_reads_todays_weekday_as_last_week_when_that_moment_is_still_ahead(self) -> None:
        assert resolve_instant("thursday 18:00", now=THURSDAY) == datetime(2026, 8, 6, 18, 0, tzinfo=UTC)


class TestIsoStamps:
    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("2026-08-11", datetime(2026, 8, 11, 0, 0, tzinfo=UTC)),
            ("2026-08-11T12:00", datetime(2026, 8, 11, 12, 0, tzinfo=UTC)),
            ("2026-08-11 12:00:30", datetime(2026, 8, 11, 12, 0, 30, tzinfo=UTC)),
        ],
    )
    def test_adopts_the_current_offset_when_none_is_given(self, spec: str, expected: datetime) -> None:
        assert resolve_instant(spec, now=THURSDAY) == expected

    def test_keeps_an_explicit_offset(self) -> None:
        vienna = timezone(timedelta(hours=2))

        assert resolve_instant("2026-08-11T12:00+02:00", now=THURSDAY) == datetime(2026, 8, 11, 12, 0, tzinfo=vienna)


class TestUnreadableArguments:
    @pytest.mark.parametrize("spec", ["", "   ", "last tuesday", "yesterday", "2d ago", "2026-13-45"])
    def test_are_refused_with_the_accepted_forms_named(self, spec: str) -> None:
        with pytest.raises(TimeSpecError) as failure:
            resolve_instant(spec, now=THURSDAY)

        assert "ISO-8601" in str(failure.value)


class TestMeasurementWindow:
    def test_cli_refuses_a_reversed_window_before_reading_any_capture(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        with pytest.raises(SystemExit) as failure:
            call_command(
                "notion",
                "diff",
                "2222cafe-2222-8222-8afe-2222cafe2222",
                since="2026-12-11T12:00Z",
                until="2026-12-11T12:30+01:00",
                nearest=True,
            )
        assert failure.value.code == 1
        assert "before" in capsys.readouterr().err

    def test_mcp_refuses_a_reversed_window_before_reading_any_capture(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        with pytest.raises(ToolError, match="before"):
            async_to_sync(notion_page_diff)(
                "2222cafe-2222-8222-8afe-2222cafe2222", since="2026-12-11T12:00Z", until="2026-12-11T12:30+01:00"
            )

    def test_a_local_calendar_date_uses_the_offset_on_that_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        try:
            with monkeypatch.context() as environment:
                environment.setenv("TZ", "Europe/Vienna")
                time.tzset()
                local_winter = datetime(2026, 12, 11, 12)
                result = resolve_instant("2026-07-01T12:00", now=local_winter)
                assert result.utcoffset() == timedelta(hours=2)
        finally:
            time.tzset()

    @pytest.mark.parametrize("spec", ["2026-03-29T02:30", "2026-10-25T02:30"])
    def test_a_missing_or_repeated_wall_time_requires_an_explicit_offset(self, spec: str) -> None:
        clock = datetime(2026, 12, 11, 12, tzinfo=ZoneInfo("Europe/Vienna"))
        with pytest.raises(TimeSpecError, match="offset"):
            resolve_instant(spec, now=clock)

    def test_elapsed_hours_cross_the_clock_change_once(self) -> None:
        now = datetime(2026, 3, 29, 4, tzinfo=ZoneInfo("Europe/Vienna"))
        assert resolve_instant("2h", now=now).astimezone(UTC) == datetime(2026, 3, 29, tzinfo=UTC)

    @pytest.mark.parametrize("spec", ["thursday 25:00", "999999999999999999999w"])
    def test_out_of_range_fields_raise_the_time_input_error(self, spec: str) -> None:
        with pytest.raises(TimeSpecError):
            resolve_instant(spec, now=THURSDAY)
