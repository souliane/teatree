"""Daily log files keep at least two weeks within a fixed disk ceiling, and no process renames another's file."""

import logging
import logging.config
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from teatree.config import default_logging
from teatree.config.log_file import BUDGET_MARKER, CEILING_BYTES, KEEP_DAYS, MARKER_ROOM_BYTES, DailyLogFile
from tests._logging_state import logging_tree_restored

DAY_ONE = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
SMALL_BUDGET = 2_000
LINE = "x" * 99
LARGEST_DAY_BYTES = SMALL_BUDGET + len(LINE) + len(BUDGET_MARKER) + 1


def _record(at: datetime, message: str = LINE) -> logging.LogRecord:
    record = logging.makeLogRecord(
        {"name": "teatree.test", "levelno": logging.INFO, "levelname": "INFO", "msg": message}
    )
    record.created = at.timestamp()
    return record


def _handler(directory: Path, *, budget: int = SMALL_BUDGET) -> DailyLogFile:
    handler = DailyLogFile(directory, day_budget_bytes=budget)
    handler.setFormatter(logging.Formatter("{message}", style="{"))
    return handler


def _dated_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("teatree-*.log"))


def test_each_record_lands_in_the_file_of_its_utc_day(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    handler.handle(_record(datetime(2026, 11, 26, 23, 59, 59, tzinfo=UTC), "before midnight"))
    handler.handle(_record(datetime(2026, 11, 27, 0, 0, 1, tzinfo=UTC), "after midnight"))
    handler.close()

    assert (tmp_path / "teatree-2026-11-26.log").read_text() == "before midnight\n"
    assert (tmp_path / "teatree-2026-11-27.log").read_text() == "after midnight\n"


def test_sixteen_over_budget_days_keep_the_newest_fifteen_each_cut_at_its_budget(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    for day in range(16):
        for _ in range(60):
            handler.handle(_record(DAY_ONE + timedelta(days=day)))
    handler.close()

    files = _dated_files(tmp_path)
    assert [file.name for file in files] == [f"teatree-2026-11-{day:02d}.log" for day in range(2, 17)]
    assert all(SMALL_BUDGET <= file.stat().st_size <= LARGEST_DAY_BYTES for file in files)
    assert all(file.read_text().count(BUDGET_MARKER) == 1 for file in files)


def test_a_day_under_its_budget_carries_no_marker(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    for _ in range(5):
        handler.handle(_record(DAY_ONE))
    handler.close()

    assert BUDGET_MARKER not in (tmp_path / "teatree-2026-11-01.log").read_text()


def test_a_legacy_rotation_older_than_the_retention_is_pruned_and_a_recent_one_kept(tmp_path: Path) -> None:
    stale, recent = tmp_path / "teatree.log.3", tmp_path / "teatree.log"
    for legacy, age in ((stale, KEEP_DAYS + 2), (recent, 1)):
        legacy.write_text("old\n")
        stamp = (DAY_ONE - timedelta(days=age)).timestamp()
        legacy.touch()
        os.utime(legacy, (stamp, stamp))
    handler = _handler(tmp_path)
    handler.handle(_record(DAY_ONE))
    handler.close()

    assert not stale.exists()
    assert recent.exists()


def test_one_oversized_record_cannot_push_a_day_past_its_budget_and_marker_room(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    four_byte_character = "\U0001d11e"
    for _ in range(3):
        handler.handle(_record(DAY_ONE, four_byte_character * (3 * 1024 * 1024)))
    handler.close()

    day_file = tmp_path / "teatree-2026-11-01.log"
    assert day_file.stat().st_size <= SMALL_BUDGET + MARKER_ROOM_BYTES
    assert BUDGET_MARKER in day_file.read_text(encoding="utf-8")


def test_a_file_named_like_a_day_log_but_not_a_date_is_neither_pruned_nor_fatal(tmp_path: Path) -> None:
    notes = tmp_path / "teatree-notes.log"
    notes.write_text("kept\n")
    handler = _handler(tmp_path)
    handler.handle(_record(DAY_ONE))
    handler.close()

    assert notes.read_text() == "kept\n"
    assert (tmp_path / "teatree-2026-11-01.log").exists()


def test_a_failure_while_switching_day_is_reported_to_the_logging_error_hook_and_later_lines_still_land(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    expired_but_not_removable = tmp_path / "teatree-2026-10-01.log"
    expired_but_not_removable.mkdir()
    (expired_but_not_removable / "kept").write_text("x")
    handler = _handler(tmp_path)

    handler.handle(_record(DAY_ONE, "dropped with the failed switch"))
    handler.handle(_record(DAY_ONE, "written after it"))
    handler.close()

    assert "--- Logging error ---" in capsys.readouterr().err
    assert (tmp_path / "teatree-2026-11-01.log").read_text() == "written after it\n"


def test_the_shipped_constants_keep_two_weeks_under_two_gibibytes() -> None:
    assert KEEP_DAYS >= 15
    assert CEILING_BYTES < 2 * 1024**3


def test_two_processes_appending_to_one_file_lose_no_line(tmp_path: Path) -> None:
    script = (
        "import logging, sys\n"
        "from datetime import UTC, datetime\n"
        "from pathlib import Path\n"
        "from teatree.config.log_file import DailyLogFile\n"
        "handler = DailyLogFile(Path(sys.argv[1]))\n"
        "handler.setFormatter(logging.Formatter('{message}', style='{'))\n"
        "for number in range(int(sys.argv[3])):\n"
        "    fields = {'name': 'p', 'levelno': 20, 'levelname': 'INFO', 'msg': f'{sys.argv[2]}-{number}'}\n"
        "    record = logging.makeLogRecord(fields)\n"
        "    record.created = datetime(2026, 11, 27, 12, tzinfo=UTC).timestamp()\n"
        "    handler.handle(record)\n"
        "handler.close()\n"
    )
    lines = 300
    processes = [
        subprocess.Popen([sys.executable, "-c", script, str(tmp_path), name, str(lines)], cwd=tmp_path)
        for name in ("a", "b")
    ]
    assert [process.wait(timeout=120) for process in processes] == [0, 0]

    written = (tmp_path / "teatree-2026-11-27.log").read_text().splitlines()
    assert sorted(written) == sorted(f"{name}-{number}" for name in ("a", "b") for number in range(lines))


def test_default_logging_sets_both_handlers_to_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    handlers = default_logging("test-ns")["handlers"]
    assert {name: handlers[name]["level"] for name in ("file", "console")} == {"file": "INFO", "console": "INFO"}


def test_the_configured_file_handler_writes_utc_times_whatever_the_process_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        with logging_tree_restored():
            logging.config.dictConfig(default_logging("test-ns"))
            record = logging.makeLogRecord(
                {"name": "teatree.probe", "levelno": logging.WARNING, "levelname": "WARNING"}
            )
            record.msg, record.created, record.msecs = (
                "probe line",
                datetime(2026, 11, 27, 6, 4, 58, tzinfo=UTC).timestamp(),
                757.0,
            )
            logging.getLogger("teatree.probe").handle(record)
    finally:
        monkeypatch.undo()
        time.tzset()

    written = (tmp_path / "data" / "test-ns" / "logs" / "teatree-2026-11-27.log").read_text()
    assert written.splitlines() == ["2026-11-27 06:04:58,757 WARNING teatree.probe probe line"]
