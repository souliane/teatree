# test-path: cross-cutting
"""Django-free WRITER for the control database's config store (the gate self-rescue path).

``teatree.config.cold_writer.write_setting`` is the write-side twin of ``cold_reader`` — the
Django-free write ``t3 gate`` uses so its cold-hook toggle lands on the SAME store the reader
reads. These tests drive it against the committed control store and read back through the
live ``cold_reader`` — no mocks — so the upsert, the round-trip, the audit row and the
three-way :class:`WriteResult` classification (committed write, no usable store, write failed
with the table present) are exercised against an actual PostgreSQL database.
"""

from collections.abc import Callable, Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest

from teatree.config import cold_reader, cold_writer
from teatree.config.cold_writer import WriteResult
from teatree.config.control_database import URL_SETTING, describe_target
from teatree.config.value_visibility import MASKED
from teatree.config.write_validation import ConfigWriteValue
from tests._control_db_faults import (
    UNREACHABLE_CONTROL_DB_URL,
    table_locked_exclusively,
    url_of_a_database_without_the_tables,
    url_of_an_absent_database,
    url_of_an_unreachable_server,
)
from tests._control_store import ControlStore

_SENTINEL_PASSWORD = "not-a-real-password-3f1a"


def _with_a_password(url: str) -> str:
    """*url* carrying a password, so a check that it is never shown has one to look for; trust auth ignores it."""
    parts = urlsplit(url)
    if parts.password:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{parts.username or 'postgres'}:{_SENTINEL_PASSWORD}@{host}"))


def _audit_rows(store: ControlStore, key: str) -> list[tuple[object, ...]]:
    return store.rows(
        "SELECT action, old_value, new_value, written_by FROM teatree_config_setting_change WHERE key=%s ORDER BY id",
        (key,),
    )


def _stored_tables(store: ControlStore) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    return (
        store.rows("SELECT * FROM teatree_config_setting ORDER BY id"),
        store.rows("SELECT * FROM teatree_config_setting_change ORDER BY id"),
    )


@pytest.fixture
def audit_table_refusing_rows(control_store: ControlStore) -> Iterator[None]:
    control_store.execute(
        "ALTER TABLE teatree_config_setting_change ADD CONSTRAINT refuse_audit_rows CHECK (false) NOT VALID"
    )
    yield
    control_store.execute("ALTER TABLE teatree_config_setting_change DROP CONSTRAINT refuse_audit_rows")


@pytest.fixture
def audit_table_absent(control_store: ControlStore) -> Iterator[None]:
    control_store.execute("ALTER TABLE teatree_config_setting_change RENAME TO teatree_config_setting_change_held")
    yield
    control_store.execute("ALTER TABLE teatree_config_setting_change_held RENAME TO teatree_config_setting_change")


class TestWriteRoundTrip:
    def test_review_phase_refuses_the_live_store(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_CONFIG_WRITE_PHASE", "reviewing")
        with pytest.raises(ValueError, match="review or critic"):
            cold_writer.write_setting("worker_quiescing", value=False)
        assert cold_reader.read_setting("worker_quiescing") is None
        assert _stored_tables(control_store) == ([], [])

    @pytest.mark.usefixtures("control_store")
    def test_write_then_cold_read(self) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=False).result is WriteResult.WROTE
        assert cold_reader.read_setting("worker_quiescing", scope="") is False

    def test_overlay_scope_is_written_under_its_own_row(self, control_store: ControlStore) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=True, scope="my-overlay").result is WriteResult.WROTE
        assert control_store.setting("worker_quiescing", scope="my-overlay") is True
        assert control_store.setting("worker_quiescing") is None

    def test_write_is_an_upsert_not_a_duplicate(self, control_store: ControlStore) -> None:
        assert cold_writer.write_setting("skill_loading_gate_enabled", value=True).result is WriteResult.WROTE
        assert cold_writer.write_setting("skill_loading_gate_enabled", value=False).result is WriteResult.WROTE
        count = control_store.rows(
            "SELECT COUNT(*) FROM teatree_config_setting WHERE scope='' AND key='skill_loading_gate_enabled'"
        )[0][0]
        assert count == 1
        assert cold_reader.read_setting("skill_loading_gate_enabled", scope="") is False

    def test_explicit_url_targets_that_database_and_names_it(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        outcome = cold_writer.write_setting("out_of_band_merge_gate_enabled", value=False, db_url=control_store.url)
        assert outcome.result is WriteResult.WROTE
        assert outcome.db == describe_target(control_store.url)
        assert outcome.detail == ""
        assert cold_reader.read_setting("out_of_band_merge_gate_enabled", db_url=control_store.url) is False

    def test_a_rescue_write_records_the_previous_value_in_the_same_database(self, control_store: ControlStore) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=True).result is WriteResult.WROTE
        assert cold_writer.write_setting("worker_quiescing", value=False).result is WriteResult.WROTE
        assert _audit_rows(control_store, "worker_quiescing") == [
            ("set", None, True, "cold-writer"),
            ("set", True, False, "cold-writer"),
        ]
        provenance = control_store.rows(
            "SELECT seeded_by, written_by FROM teatree_config_setting WHERE key='worker_quiescing'"
        )
        assert provenance == [("", "cold-writer")]

    def test_rewriting_the_same_value_adds_no_audit_row(self, control_store: ControlStore) -> None:
        cold_writer.write_setting("worker_quiescing", value=True)
        cold_writer.write_setting("worker_quiescing", value=True)
        assert _audit_rows(control_store, "worker_quiescing") == [("set", None, True, "cold-writer")]

    def test_unusable_audit_table_keeps_rescue_write(
        self, audit_table_refusing_rows: None, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=False).result is WriteResult.WROTE
        assert cold_reader.read_setting("worker_quiescing") is False
        assert "audit" in capsys.readouterr().err

    def test_missing_audit_table_is_loud_but_keeps_the_rescue_write(
        self, audit_table_absent: None, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=False).result is WriteResult.WROTE
        assert cold_reader.read_setting("worker_quiescing") is False
        assert "WARNING" in capsys.readouterr().err

    def test_rescue_write_takes_ownership_from_seed(self, control_store: ControlStore) -> None:
        control_store.execute(
            "INSERT INTO teatree_config_setting "
            "(scope, key, value, created_at, updated_at, seeded_by, written_by, seed_value) "
            "VALUES ('', 'worker_quiescing', 'true'::jsonb, now(), now(), 'deploy', 'deploy', 'true'::jsonb)"
        )
        assert cold_writer.write_setting("worker_quiescing", value=False).result is WriteResult.WROTE
        row = control_store.rows(
            "SELECT value, seeded_by, written_by, seed_value FROM teatree_config_setting WHERE key='worker_quiescing'"
        )
        assert row == [(False, "", "cold-writer", None)]

    def test_a_sensitive_value_is_masked_in_history_old_and_new(self, control_store: ControlStore) -> None:
        control_store.set_setting("operator_oauth_apps", {"leak": ["private-marker"]})

        outcome = cold_writer.write_setting("operator_oauth_apps", {"leak": ["other-marker"]})

        assert outcome.result is WriteResult.WROTE
        assert _audit_rows(control_store, "operator_oauth_apps") == [("set", MASKED, MASKED, "cold-writer")]


class TestNoStoreIsClassified:
    """An absent, unreachable or unmigrated store cannot accept a gate write."""

    def test_no_control_database_is_no_tier(self) -> None:
        outcome = cold_writer.write_setting("worker_quiescing", value=False)
        assert outcome.result is WriteResult.NO_DB_TIER
        assert outcome.db == describe_target("")
        assert outcome.detail == "no control database URL is set"

    @pytest.mark.parametrize(
        "unusable_url",
        [url_of_an_unreachable_server, url_of_an_absent_database],
        ids=["unreachable-server", "absent-database"],
    )
    def test_a_store_that_cannot_be_opened_is_no_tier_and_names_the_target_without_credentials(
        self, control_store: ControlStore, unusable_url: Callable[[ControlStore], str]
    ) -> None:
        url = _with_a_password(unusable_url(control_store))
        outcome = cold_writer.write_setting("worker_quiescing", value=False, db_url=url)
        assert outcome.result is WriteResult.NO_DB_TIER
        assert outcome.db == describe_target(url)
        assert outcome.detail
        assert urlsplit(url).password not in outcome.db + outcome.detail

    def test_missing_table_is_no_tier(self, control_store: ControlStore) -> None:
        url = url_of_a_database_without_the_tables(control_store)
        outcome = cold_writer.write_setting("worker_quiescing", value=False, db_url=url)
        assert outcome.result is WriteResult.NO_DB_TIER
        assert outcome.db == describe_target(url)
        assert outcome.detail == "no teatree_config_setting table"


class TestABusyStoreWithTheTableIsWriteFailed:
    """A locked store WITH the table present returns ``WRITE_FAILED`` — distinct from ``NO_DB_TIER``.

    The seeded row is still authoritative and the reader still returns it once the lock is
    gone, so the write failure must NOT be conflated with an absent store. The table-existence
    probe, not an error-code guess, tells the two apart.
    """

    def test_locked_store_with_table_is_write_failed_and_leaves_the_row_untouched(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert cold_writer.write_setting("worker_quiescing", value=True).result is WriteResult.WROTE
        before = _stored_tables(control_store)
        monkeypatch.setattr(cold_writer, "_LOCK_TIMEOUT", "100ms")

        with table_locked_exclusively(control_store):
            outcome = cold_writer.write_setting("worker_quiescing", value=False)

        assert outcome.result is WriteResult.WRITE_FAILED
        assert outcome.db == describe_target(control_store.url)
        assert "lock timeout" in outcome.detail
        assert _stored_tables(control_store) == before
        assert cold_reader.read_setting("worker_quiescing", scope="") is True


class TestRescueWriteHonoursDeclaredBounds:
    """The Django-free writer refuses what the manager refuses, and never locks a gate out."""

    @pytest.mark.parametrize(
        ("key", "value"),
        [("review_auto_daily_cap", 3000), ("review_auto_daily_cap", 0), ("worker_quiescing", False)],
    )
    def test_an_in_range_or_boolean_gate_value_still_writes_and_is_audited(
        self, control_store: ControlStore, key: str, value: ConfigWriteValue
    ) -> None:
        assert cold_writer.write_setting(key, value).result is WriteResult.WROTE

        assert cold_reader.read_setting(key) == value
        assert _audit_rows(control_store, key) == [("set", None, value, "cold-writer")]
