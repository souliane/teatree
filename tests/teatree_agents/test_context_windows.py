"""A context-window tuning value that cannot be read falls back to its shipped default; nothing else does."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import psycopg2
import pytest

from teatree import paths
from teatree.agents import context_windows
from teatree.agents.context_windows import KEY, configured_context_windows
from teatree.agents.degraded_tuning import degraded_tuning_values
from teatree.agents.runner_preparation import _native_compaction_env
from teatree.config import cold_reader
from teatree.config.registries import COLD_SETTINGS
from tests._control_store import SCHEMA, ControlStore

_WARNING = "agent_model_context_windows"

if TYPE_CHECKING:
    from teatree.agents.harness_dispatch import DispatchHarness


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(context_windows, "_warned", set())


def _unreachable_server(_store: ControlStore) -> str:
    return "postgresql://nobody@127.0.0.1:1/absent"


def _database_without_the_table(store: ControlStore) -> str:
    return store.url.replace(SCHEMA, "information_schema")


@contextmanager
def _table_held_exclusively(store: ControlStore) -> Iterator[None]:
    holder = psycopg2.connect(store.url)
    try:
        with holder.cursor() as cursor:
            cursor.execute("LOCK TABLE teatree_config_setting IN ACCESS EXCLUSIVE MODE")
        yield
    finally:
        holder.rollback()
        holder.close()


class TestAReadableStoreIsUsedAsBefore:
    def test_a_stored_window_is_returned(self, control_store: ControlStore) -> None:
        control_store.set_setting(KEY, {"some-model": 50_000, "bad": -1, "also-bad": True})

        assert configured_context_windows(db_url=control_store.url) == {"some-model": 50_000}

    def test_an_unset_key_is_the_shipped_default(self, control_store: ControlStore) -> None:
        assert configured_context_windows(db_url=control_store.url) == COLD_SETTINGS[KEY].default


class TestAnUnreadableStoreFallsBackToTheShippedDefault:
    @pytest.mark.parametrize("make_url", [_unreachable_server, _database_without_the_table])
    def test_an_unreachable_or_unmigrated_database_gives_the_shipped_default(
        self, make_url: Callable[[ControlStore], str], control_store: ControlStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            windows = configured_context_windows(db_url=make_url(control_store))

        assert windows == COLD_SETTINGS[KEY].default
        assert [r for r in caplog.records if _WARNING in r.getMessage()]

    def test_a_table_held_past_the_statement_timeout_gives_the_shipped_default(
        self, control_store: ControlStore
    ) -> None:
        control_store.set_setting(KEY, {"some-model": 1000})

        with _table_held_exclusively(control_store):
            windows = configured_context_windows(db_url=control_store.url)

        assert windows == COLD_SETTINGS[KEY].default

    def test_the_warning_is_logged_once_per_process_not_once_per_read(
        self, control_store: ControlStore, caplog: pytest.LogCaptureFixture
    ) -> None:
        url = _database_without_the_table(control_store)

        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                configured_context_windows(db_url=url)

        assert len([r for r in caplog.records if _WARNING in r.getMessage()]) == 1

    def test_the_fallback_is_recorded_for_the_doctor(self, control_store: ControlStore) -> None:
        configured_context_windows(db_url=_database_without_the_table(control_store))

        degraded = degraded_tuning_values()

        assert KEY in degraded
        assert degraded[KEY]["reason"]

    def test_a_later_readable_read_clears_the_signal(self, control_store: ControlStore) -> None:
        configured_context_windows(db_url=_database_without_the_table(control_store))

        configured_context_windows(db_url=control_store.url)

        assert degraded_tuning_values() == {}


class TestOnlyThisKeyFallsBack:
    def test_the_helper_reads_exactly_the_one_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[str] = []

        def read(key: str, **_kwargs: object) -> cold_reader.SettingRead:
            asked.append(key)
            return cold_reader.SettingRead({}, readable=True)

        monkeypatch.setattr(cold_reader, "read_setting_confirmed", read)

        configured_context_windows()

        assert asked == [KEY]

    def test_every_other_key_on_the_same_unreadable_store_still_reads_as_unreadable(
        self, control_store: ControlStore
    ) -> None:
        url = _database_without_the_table(control_store)

        for key in ("operator_oauth_apps", "admin_card_channel", "worker_quiescing"):
            assert cold_reader.read_setting_confirmed(key, db_url=url).readable is False


class TestTheOwnersRunSurvivesIt:
    def test_the_claude_compaction_env_is_built_from_the_default_instead_of_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            cold_reader, "read_setting_confirmed", lambda *_a, **_k: cold_reader.SettingRead(None, readable=False)
        )
        dispatch = SimpleNamespace(name="claude_sdk", model="claude-sonnet-5-5")

        env = _native_compaction_env({}, cast("DispatchHarness", dispatch))

        assert env is not None
        assert env["DISABLE_AUTO_COMPACT"] == "0"
        assert int(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) > 0
