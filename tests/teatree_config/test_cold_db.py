"""Integration tests for the Django-free PostgreSQL plumbing (`cold_db`).

The raw read layer under `cold_reader`: control-database URL resolution, the read-only session,
the single-row read, and the generic existence probe. Every test reads a REAL control store over
its own connection, so the fail-open and read-only behaviour is exercised against an actual
PostgreSQL database.
"""

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.config import cold_db
from teatree.config.cold_db import ColdReadError, fetch_one, fetch_one_confirmed, read_readonly, row_exists
from teatree.config.control_database import URL_SETTING
from tests._control_db_faults import (
    UNREACHABLE_CONTROL_DB_URL,
    table_locked_exclusively,
    url_of_a_database_without_the_tables,
    url_of_an_unreachable_server,
)
from tests._control_store import ControlStore

_MODE_ROW = "SELECT 1 FROM teatree_config_setting WHERE key=%s LIMIT 1"
_MODE_VALUE = "SELECT value FROM teatree_config_setting WHERE key=%s"


class TestAnInvalidUrl:
    @pytest.mark.parametrize(
        "url",
        ["mysql://operator:s3cret-pw@db.internal/control", "postgresql://operator:s3cret-pw@db.internal:port/control"],
        ids=["not-postgresql", "bad-port"],
    )
    def test_is_unreadable_and_never_repeats_the_password(self, url: str) -> None:
        with pytest.raises(ColdReadError) as refused:
            read_readonly(url, lambda cursor: cursor.fetchone())

        assert "s3cret-pw" not in str(refused.value)
        assert row_exists(_MODE_ROW, ("mode",), on_error=True, db_url=url) is True
        assert row_exists(_MODE_ROW, ("mode",), on_error=False, db_url=url) is False


class TestRowExists:
    """`row_exists` is the Django-free existence probe backing the UPS fast path."""

    def test_true_when_a_row_matches(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        assert row_exists(_MODE_ROW, ("mode",), on_error=True, db_url=control_store.url) is True

    def test_false_when_query_runs_but_matches_nothing(self, control_store: ControlStore) -> None:
        # Confirmed empty → False regardless of on_error (anti-vacuous: on_error=True).
        control_store.set_setting("mode", "auto")
        assert row_exists(_MODE_ROW, ("absent",), on_error=True) is False

    def test_no_control_database_returns_on_error(self) -> None:
        assert row_exists(_MODE_ROW, ("mode",), on_error=True) is True
        assert row_exists(_MODE_ROW, ("mode",), on_error=False) is False

    @pytest.mark.parametrize(
        "unusable_url",
        [url_of_an_unreachable_server, url_of_a_database_without_the_tables],
        ids=["unreachable-server", "database-without-the-table"],
    )
    def test_an_unconfirmable_probe_returns_on_error(
        self, control_store: ControlStore, unusable_url: Callable[[ControlStore], str]
    ) -> None:
        url = unusable_url(control_store)
        assert row_exists(_MODE_ROW, ("mode",), on_error=True, db_url=url) is True
        assert row_exists(_MODE_ROW, ("mode",), on_error=False, db_url=url) is False

    def test_a_table_locked_past_the_statement_timeout_returns_on_error(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # This pins the give-up VERDICT on a lock nothing will release, not how long the wait is,
        # so it need not sit out the production budget twice over.
        monkeypatch.setattr(cold_db, "STATEMENT_TIMEOUT_MS", 100)
        control_store.set_setting("mode", "auto")
        with table_locked_exclusively(control_store):
            assert row_exists(_MODE_ROW, ("mode",), on_error=True) is True
            assert row_exists(_MODE_ROW, ("mode",), on_error=False) is False

    def test_an_explicit_url_wins_over_the_environment(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control_store.set_setting("mode", "auto")
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        assert row_exists(_MODE_ROW, ("mode",), on_error=False, db_url=control_store.url) is True


class TestFetchOne:
    """`fetch_one` is the shared single-row read; the sentinel collapses to None."""

    def test_reads_the_row(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        assert fetch_one(control_store.url, _MODE_VALUE, ("mode",)) == ("auto",)

    def test_missing_row_is_none(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        assert fetch_one(control_store.url, _MODE_VALUE, ("absent",)) is None

    def test_error_collapses_to_none(self, control_store: ControlStore) -> None:
        assert fetch_one(url_of_a_database_without_the_tables(control_store), _MODE_VALUE, ("mode",)) is None

    def test_confirmed_read_tells_a_missing_row_from_an_unreadable_store(self, control_store: ControlStore) -> None:
        assert fetch_one_confirmed(control_store.url, _MODE_VALUE, ("absent",)) == (None, True)
        assert fetch_one_confirmed(UNREACHABLE_CONTROL_DB_URL, _MODE_VALUE, ("absent",)) == (None, False)


class TestReadReadonly:
    def test_the_session_refuses_a_write(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")

        with pytest.raises(ColdReadError, match="read-only"):
            read_readonly(control_store.url, lambda cursor: cursor.execute("DELETE FROM teatree_config_setting"))

        assert control_store.setting("mode") == "auto"

    def test_a_failed_query_is_a_cold_read_error(self, control_store: ControlStore) -> None:
        with pytest.raises(ColdReadError, match="teatree_nonexistent_table"):
            read_readonly(control_store.url, lambda cursor: cursor.execute("SELECT 1 FROM teatree_nonexistent_table"))

    def test_a_missing_driver_is_a_cold_read_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "psycopg2", None)

        with pytest.raises(ColdReadError, match="driver is not importable"):
            read_readonly(UNREACHABLE_CONTROL_DB_URL, lambda cursor: cursor.fetchone())

    def test_the_config_package_loads_without_the_driver(self) -> None:
        # A hook on a bare python3 imports teatree.config; only a read of the control database needs psycopg2.
        source_root = Path(cold_db.__file__).resolve().parents[2]
        code = (
            "import sys; sys.modules['psycopg2'] = None; "
            f"sys.path.insert(0, {str(source_root)!r}); import teatree.config, teatree.config.cold_reader"
        )

        loaded = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False, timeout=60
        )

        assert loaded.returncode == 0, loaded.stderr
