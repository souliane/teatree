# test-path: cross-cutting — drives tests/pg_engine, the test database engine; no src/teatree/ mirror.
import os
import re
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import close_old_connections, connection, connections
from django.test import SimpleTestCase, TestCase
from pytest_django import DjangoDbBlocker

from tests._child_pytest import run_child_pytest, run_child_pytest_sessions
from tests._pg_seed import capture_seed
from tests.db_alias import private_databases
from tests.pg_engine.databases import ENGINE, TEST_DB_URL_ENV, databases_of_the_test_url
from tests.pg_engine.ledger import read_ledger

_SECOND_LEDGER = "CREATE SCHEMA beside; CREATE TABLE beside.django_migrations (LIKE public.django_migrations)"
_FOLDED_AWAY_ROW = "INSERT INTO django_migrations (app, name, applied) VALUES ('core', '9999_folded_away', now())"


class TestTheTestEngine(TestCase):
    def test_a_test_transaction_survives_code_that_closes_old_connections(self) -> None:
        close_old_connections()

        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)

    def test_a_test_transaction_may_idle_as_long_as_its_real_work_takes(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SHOW idle_in_transaction_session_timeout")
            assert cursor.fetchone() == ("0",)

    def test_the_tests_run_on_postgresql_through_the_test_engine(self) -> None:
        assert (connection.vendor, connection.settings_dict["ENGINE"]) == ("postgresql", ENGINE)


class TestTheTestUrl(SimpleTestCase):
    def test_no_test_url_refuses_naming_the_variable(self) -> None:
        with patch.dict(os.environ, {TEST_DB_URL_ENV: " "}), pytest.raises(ImproperlyConfigured, match=TEST_DB_URL_ENV):
            databases_of_the_test_url()

    def test_the_test_url_runs_on_the_test_engine(self) -> None:
        with patch.dict(os.environ, {TEST_DB_URL_ENV: "postgresql://u:p@h:5432/control"}):
            default = databases_of_the_test_url()["default"]

        assert (default["ENGINE"], default["NAME"]) == (ENGINE, "control")


# The first private database builds the worker's migrated template: tens of seconds under two throttled workers.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("django_db_setup")
class TestAKeptWorkerDatabase:
    @pytest.mark.parametrize(
        ("change", "differs"),
        [
            pytest.param("", False, id="as migrated"),
            pytest.param("DELETE FROM django_migrations WHERE app = 'core'", True, id="core's ledger rows gone"),
            pytest.param("DROP TABLE teatree_merge_clear CASCADE", True, id="one table gone, ledger intact"),
            pytest.param(_SECOND_LEDGER, True, id="a second ledger in another schema"),
            pytest.param(_FOLDED_AWAY_ROW, True, id="a row for a migration the code no longer has"),
        ],
    )
    def test_is_kept_only_while_its_ledger_and_tables_match_the_code(
        self, django_db_blocker: DjangoDbBlocker, change: str, *, differs: bool
    ) -> None:
        with django_db_blocker.unblock(), private_databases() as new_alias:
            kept = connections[new_alias()]
            if change:
                with kept.cursor() as cursor:
                    cursor.execute(change)

            assert kept.creation.kept_database_differs_from_the_code() is differs


# Each case cuts a private copy of the worker's migrated template, which the first one may have to build.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("django_db_setup")
class TestTheLedgerReading:
    @pytest.mark.parametrize(
        ("change", "named"),
        [
            pytest.param("", [], id="as migrated"),
            pytest.param(
                "DELETE FROM django_migrations WHERE app = 'core'",
                [r"\d+ applied migration rows gone \(core\..+\)"],
                id="core's ledger rows gone",
            ),
            pytest.param(
                _SECOND_LEDGER,
                [re.escape("ledger tables in schemas ['beside', 'public'], migrated with ['public']")],
                id="a second ledger in another schema",
            ),
        ],
    )
    def test_names_what_changed_in_the_ledger_since_it_was_migrated(
        self, django_db_blocker: DjangoDbBlocker, change: str, named: list[str]
    ) -> None:
        with django_db_blocker.unblock(), private_databases() as new_alias:
            copy = connections[new_alias()]
            before = read_ledger(copy.get_connection_params())
            if change:
                with copy.cursor() as cursor:
                    cursor.execute(change)

            changes = read_ledger(copy.get_connection_params()).changes_since(before)

        assert len(changes) == len(named), changes
        for pattern, found in zip(named, changes, strict=True):
            assert re.fullmatch(pattern, found), found


@pytest.mark.usefixtures("control_store")
def test_the_cold_store_leaves_the_worker_database_with_its_one_ledger() -> None:
    assert read_ledger(connection.get_connection_params()).schemas == ("public",)


_LEDGER_CHANGING_TESTS = textwrap.dedent(
    """
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder
    from django.test import TransactionTestCase


    class TestLedger(TransactionTestCase):
        def test_a_deletes_core_from_the_ledger(self):
            MigrationRecorder(connection).migration_qs.filter(app="core").delete()

        def test_b_runs_after_it(self):
            pass
    """
)
_GUARDED_CONFIG = textwrap.dedent(
    """
    [pytest]
    addopts = --ds=tests.django_settings -p tests.pg_engine.ledger_guard -p no:cacheprovider
    django_find_project = false
    """
)


@pytest.mark.timeout(300)
def test_only_the_test_that_changes_the_ledger_fails_at_its_own_teardown_naming_the_change(
    tmp_path: Path, child_database: str
) -> None:
    result = run_child_pytest(
        tmp_path,
        {"test_ledger.py": _LEDGER_CHANGING_TESTS, "pytest.ini": _GUARDED_CONFIG},
        template=child_database,
        timeout=300,
    )

    assert result.stdout.splitlines()[-1].split(" in ")[0] == "2 passed, 1 error", result.stdout[-2500:]
    assert "ERROR at teardown of TestLedger.test_a_deletes_core_from_the_ledger" in result.stdout
    assert "test_ledger.py::TestLedger::test_a_deletes_core_from_the_ledger left the migration ledger" in result.stdout
    assert "applied migration rows gone (core." in result.stdout


@pytest.mark.parametrize("name", ["control", "test_control"])
def test_seed_capture_refuses_an_unselected_worker(pytestconfig: pytest.Config, name: str) -> None:
    with (
        patch.dict(os.environ, {TEST_DB_URL_ENV: f"postgresql://u:p@h:5432/{name}"}),
        patch.dict(connection.settings_dict, NAME=name),
        patch("tests._pg_seed._reset_to_what_the_migrations_make", side_effect=AssertionError("unexpected flush")),
        pytest.raises(RuntimeError, match="worker's test database"),
    ):
        capture_seed(pytestconfig)


_SLOW_DATABASE_SETUP = textwrap.dedent(
    """
    import time

    import pytest


    @pytest.fixture(scope="session")
    def django_db_setup(django_db_setup):
        time.sleep(4)


    @pytest.mark.timeout(2)
    def test_a_triggers_the_database_setup(db):
        pass


    @pytest.mark.timeout(2)
    def test_b_runs_past_its_own_timeout(db):
        time.sleep(4)
    """
)


def _config(*plugins: str) -> str:
    named = " ".join(f"-p {plugin}" for plugin in plugins)
    return f"[pytest]\naddopts = --ds=tests.django_settings {named} -p no:cacheprovider\ndjango_find_project = false\n"


@pytest.mark.timeout(300)
def test_the_workers_database_setup_counts_against_no_tests_timeout(tmp_path: Path, child_database: str) -> None:
    timed, untimed = tmp_path / "timed", tmp_path / "untimed"
    timed.mkdir()
    untimed.mkdir()

    without, with_plugin = run_child_pytest_sessions(
        [
            (timed, {"test_setup.py": _SLOW_DATABASE_SETUP, "pytest.ini": _config()}),
            (untimed, {"test_setup.py": _SLOW_DATABASE_SETUP, "pytest.ini": _config("tests.pg_engine.untimed_setup")}),
        ],
        template=child_database,
        timeout=300,
    )

    assert "ERROR at setup of test_a_triggers_the_database_setup" in without.stdout, without.stdout[-2500:]
    assert with_plugin.stdout.splitlines()[-1].split(" in ")[0] == "1 failed, 1 passed", with_plugin.stdout[-2500:]
    assert "FAILED test_setup.py::test_b_runs_past_its_own_timeout - Failed: Timeout" in with_plugin.stdout
