"""Tests for ``teatree.loop.admit_budget`` — the orchestrate admit-budget sidecar.

The reconciled fan-out makes ``orchestrate_phase`` a read-only budget
PLANNER: the tick persists an admit-budget *ceiling* next to ``tick-meta.json``
and the live ``claim_next`` reads it before its CAS. This module owns the
write/read of that sidecar key.

The reader has a ``written_at`` TTL (~2x the tick cadence) and **fails open to
UNCLAMPED** (returns ``None``) when the budget is absent, stale, or corrupt — a
dead loop must never wrongly clamp live dispatch.
"""

import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from teatree.loop import tick_freshness
from teatree.loop.admit_budget import BUDGET_KEY, read_admit_budget, write_admit_budget


class TestAdmitBudgetRoundTrip:
    def test_write_then_read_returns_the_budget(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        write_admit_budget(3, statusline_path=sl)
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) == 3

    def test_write_zero_budget_is_readable_as_zero(self, tmp_path: Path) -> None:
        # Zero is a real clamp (claim nothing), distinct from absence (unclamped).
        sl = tmp_path / "statusline.txt"
        write_admit_budget(0, statusline_path=sl)
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) == 0

    def test_write_creates_the_sidecar_beside_the_statusline(self, tmp_path: Path) -> None:
        sl = tmp_path / "nested" / "statusline.txt"
        write_admit_budget(2, statusline_path=sl)
        meta = sl.with_name("tick-meta.json")
        assert meta.is_file()
        payload = json.loads(meta.read_text(encoding="utf-8"))
        assert payload[BUDGET_KEY] == 2

    def test_write_preserves_existing_tick_meta_keys(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({"next_epoch": 999, "cadence": 720}) + "\n", encoding="utf-8")
        write_admit_budget(1, statusline_path=sl)
        payload = json.loads(meta.read_text(encoding="utf-8"))
        assert payload["next_epoch"] == 999  # untouched
        assert payload[BUDGET_KEY] == 1


class TestAdmitBudgetFailOpen:
    def test_absent_sidecar_reads_none_unclamped(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None

    def test_absent_budget_key_reads_none_unclamped(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({"next_epoch": 1, "cadence": 720}) + "\n", encoding="utf-8")
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None

    def test_corrupt_sidecar_reads_none_unclamped(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text("not json {{{", encoding="utf-8")
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None

    def test_non_int_budget_value_reads_none_unclamped(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(
            json.dumps({BUDGET_KEY: "three", f"{BUDGET_KEY}_written_at": time.time()}) + "\n",
            encoding="utf-8",
        )
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None

    def test_stale_budget_past_ttl_is_ignored_unclamped(self, tmp_path: Path) -> None:
        # written_at older than ~2x cadence → a dead loop wrote it → ignore it,
        # fail open to UNCLAMPED so live dispatch is never wrongly throttled.
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        cadence = 720
        stale_at = time.time() - (2 * cadence + 60)
        meta.write_text(
            json.dumps({BUDGET_KEY: 1, f"{BUDGET_KEY}_written_at": stale_at}) + "\n",
            encoding="utf-8",
        )
        assert read_admit_budget(statusline_path=sl, cadence_seconds=cadence) is None

    def test_fresh_budget_within_ttl_is_honoured(self, tmp_path: Path) -> None:
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        cadence = 720
        fresh_at = time.time() - 10
        meta.write_text(
            json.dumps({BUDGET_KEY: 2, f"{BUDGET_KEY}_written_at": fresh_at}) + "\n",
            encoding="utf-8",
        )
        assert read_admit_budget(statusline_path=sl, cadence_seconds=cadence) == 2

    def test_missing_written_at_is_treated_as_stale_unclamped(self, tmp_path: Path) -> None:
        # A budget with no timestamp cannot be proven fresh → fail open.
        sl = tmp_path / "statusline.txt"
        meta = sl.with_name("tick-meta.json")
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(json.dumps({BUDGET_KEY: 5}) + "\n", encoding="utf-8")
        assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None


def test_a_budget_published_during_a_slow_tick_survives_the_freshness_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sl = tmp_path / "statusline.txt"
    write_admit_budget(3, statusline_path=sl)

    def publish_during_probe(_previous: object, *, now: int) -> dict:
        assert now > 0
        child = """
import sys
from pathlib import Path
from teatree.loop.admit_budget import write_admit_budget
write_admit_budget(0, statusline_path=Path(sys.argv[1]))
"""
        subprocess.run([sys.executable, "-c", child, str(sl)], check=True, timeout=10)
        return {}

    monkeypatch.setattr(tick_freshness, "_collect_repo_freshness", publish_during_probe)
    tick_freshness._write_tick_meta(dt.datetime.now(dt.UTC), target=sl)

    assert read_admit_budget(statusline_path=sl, cadence_seconds=720) == 0


def test_a_tick_that_finishes_late_cannot_replace_a_newer_freshness_header(tmp_path: Path) -> None:
    sl = tmp_path / "statusline.txt"
    newer = dt.datetime.now(dt.UTC)
    tick_freshness._write_tick_meta(newer, target=sl)
    meta = sl.with_name("tick-meta.json")
    published = meta.read_bytes()

    tick_freshness._write_tick_meta(newer - dt.timedelta(minutes=5), target=sl)

    assert meta.read_bytes() == published


def test_a_claimer_already_reading_sees_one_complete_budget_snapshot(tmp_path: Path) -> None:
    sl = tmp_path / "statusline.txt"
    write_admit_budget(3, statusline_path=sl)
    meta = sl.with_name("tick-meta.json")
    meta.chmod(0o640)
    with meta.open("rb") as reader:
        write_admit_budget(0, statusline_path=sl)
        assert json.load(reader)[BUDGET_KEY] == 3
    assert meta.stat().st_mode & 0o777 == 0o640
    assert read_admit_budget(statusline_path=sl, cadence_seconds=720) == 0


def test_an_interrupted_publication_preserves_the_previous_budget(tmp_path: Path) -> None:
    sl = tmp_path / "statusline.txt"
    meta = sl.with_name("tick-meta.json")
    meta.write_text(json.dumps({"other": "x" * 2048}))
    write_admit_budget(3, statusline_path=sl)
    previous = meta.read_bytes()
    child = """
import resource, signal, sys
from pathlib import Path
from teatree.loop.admit_budget import write_admit_budget
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))
try:
    write_admit_budget(0, statusline_path=Path(sys.argv[1]))
except OSError:
    sys.exit(7)
"""
    result = subprocess.run([sys.executable, "-c", child, str(sl)], check=False, timeout=10)

    assert result.returncode == 7
    assert meta.read_bytes() == previous


def test_invalid_utf8_from_an_old_writer_is_unusable_and_can_be_replaced(tmp_path: Path) -> None:
    sl = tmp_path / "statusline.txt"
    sl.with_name("tick-meta.json").write_bytes(b'{"truncated":"\xff')

    assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None
    write_admit_budget(0, statusline_path=sl)
    assert read_admit_budget(statusline_path=sl, cadence_seconds=720) == 0


def test_a_failed_read_cannot_erase_an_existing_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sl = tmp_path / "statusline.txt"
    write_admit_budget(3, statusline_path=sl)
    meta = sl.with_name("tick-meta.json")
    previous = meta.read_bytes()

    def unreadable(*args: object, **kwargs: object) -> str:
        raise PermissionError("could not read metadata")

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert read_admit_budget(statusline_path=sl, cadence_seconds=720) is None
    with pytest.raises(PermissionError):
        write_admit_budget(0, statusline_path=sl)
    assert meta.read_bytes() == previous
