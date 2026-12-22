"""The writer's own record of every write: the cap counts in it, across runs, and nothing but the writer can reach it."""

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from teatree.forge_writer.ledger import Caller, Ledger
from teatree.forge_writer.limits import WriteLimits, WriteLimitsError

PRODUCT = "example-group/example-product"
ITEM = "merge_requests/7"
HOUR = 3600.0
DAY = 86400.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def _reserve(ledger: Ledger, limits: WriteLimits, *, item: str = ITEM, run_id: str = "run-1"):
    return ledger.reserve(project=PRODUCT, item=item, kind="note", caller=Caller(run_id), limits=limits)


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def ledger(tmp_path: Path, clock: _Clock) -> Ledger:
    return Ledger(tmp_path / "state" / "ledger.db", clock=clock)


class TestTheCapPerItemPerHour:
    def test_writes_up_to_the_cap_are_allowed_and_the_next_is_refused_by_name(self, ledger: Ledger) -> None:
        limits = WriteLimits(per_item_per_hour=2, per_day=100)

        allowed = [_reserve(ledger, limits).refusal for _ in range(2)]
        refused = _reserve(ledger, limits)

        assert allowed == ["", ""]
        assert PRODUCT in refused.refusal
        assert ITEM in refused.refusal
        assert "2 writes" in refused.refusal

    def test_a_refusal_is_recorded_and_does_not_count_against_the_cap(self, ledger: Ledger, clock: _Clock) -> None:
        limits = WriteLimits(per_item_per_hour=1, per_day=100)
        _reserve(ledger, limits)
        for _ in range(3):
            _reserve(ledger, limits)

        clock.now += HOUR + 1

        assert _reserve(ledger, limits).refusal == ""
        statuses = [entry.status for entry in ledger.latest(100)]
        assert statuses == ["reserved", "refused", "refused", "refused", "reserved"]

    def test_the_hour_rolls_so_the_item_can_be_written_again(self, ledger: Ledger, clock: _Clock) -> None:
        limits = WriteLimits(per_item_per_hour=1, per_day=100)
        _reserve(ledger, limits)

        assert _reserve(ledger, limits).refusal
        clock.now += HOUR + 1
        assert _reserve(ledger, limits).refusal == ""

    def test_another_item_has_its_own_count(self, ledger: Ledger) -> None:
        limits = WriteLimits(per_item_per_hour=1, per_day=100)
        _reserve(ledger, limits, item="merge_requests/7")

        assert _reserve(ledger, limits, item="merge_requests/8").refusal == ""
        assert _reserve(ledger, limits, item="issues/7").refusal == ""

    def test_a_write_that_failed_still_counts_because_it_was_sent(self, ledger: Ledger) -> None:
        limits = WriteLimits(per_item_per_hour=1, per_day=100)
        ledger.fail(_reserve(ledger, limits).row_id, "HTTP 500")

        assert _reserve(ledger, limits).refusal


class TestTheDailyTotal:
    def test_it_spans_items_and_refuses_the_write_that_would_pass_it(self, ledger: Ledger) -> None:
        limits = WriteLimits(per_item_per_hour=100, per_day=3)
        for number in range(3):
            assert _reserve(ledger, limits, item=f"merge_requests/{number}").refusal == ""

        refused = _reserve(ledger, limits, item="merge_requests/99")

        assert "3 writes" in refused.refusal
        assert "day" in refused.refusal

    def test_the_day_rolls(self, ledger: Ledger, clock: _Clock) -> None:
        limits = WriteLimits(per_item_per_hour=100, per_day=1)
        _reserve(ledger, limits)
        clock.now += DAY + 1

        assert _reserve(ledger, limits, item="merge_requests/8").refusal == ""


class TestAcrossRuns:
    def test_the_count_survives_the_writer_restarting(self, tmp_path: Path, clock: _Clock) -> None:
        limits = WriteLimits(per_item_per_hour=1, per_day=100)
        path = tmp_path / "ledger.db"
        _reserve(Ledger(path, clock=clock), limits)

        assert _reserve(Ledger(path, clock=clock), limits).refusal

    def test_racing_threads_cannot_push_the_count_past_the_cap(self, ledger: Ledger) -> None:
        limits = WriteLimits(per_item_per_hour=10, per_day=1000)
        refusals: list[str] = []

        def write_five() -> None:
            refusals.extend(_reserve(ledger, limits).refusal for _ in range(5))

        threads = [threading.Thread(target=write_five) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert refusals.count("") == 10
        assert len(refusals) == 40


class TestTheRecord:
    def test_a_landed_write_keeps_its_link_and_a_failed_one_its_reason(self, ledger: Ledger) -> None:
        limits = WriteLimits()
        landed = _reserve(ledger, limits, run_id="run-a")
        failed = _reserve(ledger, limits, item="issues/3", run_id="run-b")
        ledger.land(landed.row_id, f"https://gitlab.com/{PRODUCT}/-/{ITEM}#note_9")
        ledger.fail(failed.row_id, "HTTP 403")

        first, second = ledger.latest(100)

        assert (first.status, first.url, first.run_id, first.project, first.item, first.kind) == (
            "landed",
            f"https://gitlab.com/{PRODUCT}/-/{ITEM}#note_9",
            "run-a",
            PRODUCT,
            ITEM,
            "note",
        )
        assert (second.status, second.reason) == ("failed", "HTTP 403")

    def test_the_latest_entries_come_oldest_first_and_only_as_many_as_asked(self, ledger: Ledger) -> None:
        limits = WriteLimits()
        for number in range(5):
            _reserve(ledger, limits, item=f"merge_requests/{number}")

        assert [entry.id for entry in ledger.latest(2)] == [4, 5]

    def test_a_refusal_recorded_by_name_keeps_its_reason_and_counts_for_nothing(self, ledger: Ledger) -> None:
        ledger.refuse(project="", item="", kind="other", caller=Caller("run-x"), reason="PUT is not a comment")

        (entry,) = ledger.latest(10)

        assert (entry.status, entry.kind, entry.reason) == ("refused", "other", "PUT is not a comment")
        assert _reserve(ledger, WriteLimits(per_item_per_hour=1, per_day=1)).refusal == ""


class TestTheLimitsComeFromTheWritersEnvironment:
    def test_unset_means_the_shipped_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FACTORY_FORGE_WRITER_CAP_PER_ITEM_PER_HOUR", raising=False)
        monkeypatch.delenv("FACTORY_FORGE_WRITER_CAP_PER_DAY", raising=False)

        assert WriteLimits.from_environment() == WriteLimits()

    def test_both_are_read_from_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FACTORY_FORGE_WRITER_CAP_PER_ITEM_PER_HOUR", "5")
        monkeypatch.setenv("FACTORY_FORGE_WRITER_CAP_PER_DAY", "40")

        assert WriteLimits.from_environment() == WriteLimits(per_item_per_hour=5, per_day=40)

    @pytest.mark.parametrize(
        ("setting", "value"),
        [
            ("FACTORY_FORGE_WRITER_CAP_PER_ITEM_PER_HOUR", "21"),
            ("FACTORY_FORGE_WRITER_CAP_PER_DAY", "301"),
        ],
    )
    def test_a_value_above_the_ceiling_is_refused_and_names_it(
        self, monkeypatch: pytest.MonkeyPatch, setting: str, value: str
    ) -> None:
        monkeypatch.setenv(setting, value)

        with pytest.raises(WriteLimitsError, match="above the ceiling of 20 and 300"):
            WriteLimits.from_environment()

    @pytest.mark.parametrize("value", ["many", "0", "-3", "1.5"])
    def test_a_value_that_is_not_a_positive_whole_number_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("FACTORY_FORGE_WRITER_CAP_PER_DAY", value)

        with pytest.raises(WriteLimitsError, match="FACTORY_FORGE_WRITER_CAP_PER_DAY"):
            WriteLimits.from_environment()


class TestARecordWrittenBeforeTheOwnerVerbsIsUpgradedInPlace:
    _OLD_SCHEMA = """
        CREATE TABLE writes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, project TEXT NOT NULL, item TEXT NOT NULL,
            kind TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '', logged INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO writes (at, project, item, kind, run_id, status) VALUES (1.0, 'p', 'merge_requests/1', 'note', 'r', 'landed');
    """

    def test_opening_it_adds_the_identity_column_and_keeps_the_old_rows_and_the_cap_counts_working(
        self, tmp_path: Path, clock: _Clock
    ) -> None:
        path = tmp_path / "ledger.db"
        with closing(sqlite3.connect(path)) as old:
            old.executescript(self._OLD_SCHEMA)

        ledger = Ledger(path, clock=clock)
        reservation = _reserve(ledger, WriteLimits(20, 300))
        ledger.stamp(reservation.row_id, '{"account": "the-owner"}')

        kept, stamped = ledger.latest(10)
        assert (kept.written_as, stamped.written_as) == ("", '{"account": "the-owner"}')
        assert kept.kind == "note"
