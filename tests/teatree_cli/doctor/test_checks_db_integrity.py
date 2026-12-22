"""The doctor's control-database probe: PostgreSQL answers, the schema is migrated, a recent backup exists.

Each test drives ``_check_database_health`` against a real connection: a migrated private database, one whose
migration ledger was emptied, and an address nothing listens on. A probe that stopped asking PostgreSQL, or that
stopped reading the ledger, would pass a mocked connection and go red here.
"""

from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from pytest_django.plugin import DjangoDbBlocker

from teatree.cli.doctor import checks_db_integrity
from teatree.cli.doctor.checks_db_integrity import MAX_BACKUP_AGE_HOURS, _check_database_health
from teatree.config import control_storage
from teatree.config.control_storage import VOLUME_SAMPLE
from tests._backup_artifacts import write_backup_artifact
from tests._control_storage import volume_sample
from tests.db_alias import private_databases, register_alias, unregister_alias
from tests.teatree_core._migration_graph import core_initial_migration

UNREACHABLE_ALIAS = "unreachable_control_db"


@pytest.fixture
def migrated_database(worker_template_built: str, django_db_blocker: DjangoDbBlocker) -> Iterator[BaseDatabaseWrapper]:
    with django_db_blocker.unblock(), private_databases() as new_alias:
        connection = connections[new_alias()]
        with patch.object(checks_db_integrity, "connection", connection):
            yield connection


@pytest.fixture
def unreachable_database(django_db_blocker: DjangoDbBlocker) -> Iterator[BaseDatabaseWrapper]:
    register_alias(UNREACHABLE_ALIAS, "nothing_listens_here")
    connections.databases[UNREACHABLE_ALIAS].update(HOST="127.0.0.1", PORT="1")
    try:
        with (
            django_db_blocker.unblock(),
            patch.object(checks_db_integrity, "connection", connections[UNREACHABLE_ALIAS]),
        ):
            yield connections[UNREACHABLE_ALIAS]
    finally:
        unregister_alias(UNREACHABLE_ALIAS)


def _execute(connection: BaseDatabaseWrapper, sql: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(sql)


def test_a_migrated_database_with_a_fresh_backup_is_healthy(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))

    with volume_sample(migrated_database, free_kib=2 * 1024 * 1024):
        assert _check_database_health() is True

    output = capsys.readouterr().out
    assert "OK    Control DB: PostgreSQL" in output
    assert "migration(s) applied" in output
    assert "server data volume free 2048 MiB" in output
    assert "OK    Control DB backup: newest is 1 h old" in output


def test_an_unreadable_volume_fails_the_check_even_with_a_fresh_backup(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))

    assert _check_database_health() is False

    output = capsys.readouterr().out
    assert "server data volume free unavailable, last table vacuum" in output
    assert "OK    Control DB backup: newest is 1 h old" in output


def test_a_migrated_database_without_any_backup_warns(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check_database_health() is False

    output = capsys.readouterr().out
    assert "OK    Control DB: PostgreSQL" in output
    assert "WARN  Control DB backup: no backup exists" in output


def test_an_unreadable_backup_directory_warns_with_the_read_failure(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    backups = write_backup_artifact(timedelta(hours=1)).parent
    backups.chmod(0)
    try:
        assert _check_database_health() is False
    finally:
        backups.chmod(0o700)

    assert "WARN  Control DB backup: the backup directory cannot be read" in capsys.readouterr().out


def test_a_backup_older_than_the_limit_warns_with_its_age(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=MAX_BACKUP_AGE_HOURS + 12))

    assert _check_database_health() is False

    assert f"the newest backup is {MAX_BACKUP_AGE_HOURS + 12} h old" in capsys.readouterr().out


def test_a_database_that_never_ran_migrations_fails(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    _execute(migrated_database, "DELETE FROM django_migrations")
    write_backup_artifact(timedelta(hours=1))

    assert _check_database_health() is False

    output = capsys.readouterr().out
    assert "FAIL  Control DB schema: no migration is applied" in output
    assert "OK    Control DB backup" not in output


def test_a_database_behind_the_code_names_the_first_pending_migration(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    _execute(migrated_database, "DELETE FROM django_migrations WHERE app = 'core'")
    write_backup_artifact(timedelta(hours=1))

    assert _check_database_health() is False

    output = capsys.readouterr().out
    assert "FAIL  Control DB schema: " in output
    assert f"migration(s) pending (core.{core_initial_migration()} first)" in output
    assert "OK    Control DB backup" not in output


def test_an_unreachable_database_fails_before_any_schema_read(
    unreachable_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _check_database_health() is False

    assert "FAIL  Control DB: cannot reach PostgreSQL (OperationalError" in capsys.readouterr().out


def test_storage_reports_the_current_database_and_latest_table_vacuum(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    _execute(migrated_database, "VACUUM django_migrations")
    _execute(migrated_database, "SELECT pg_stat_force_next_flush()")
    with migrated_database.cursor() as cursor:
        cursor.execute("SELECT last_vacuum FROM pg_stat_user_tables WHERE relname = 'django_migrations'")
        (vacuumed,) = cursor.fetchall()[0]
        cursor.execute("SELECT pg_database_size(current_database())")
        (size,) = cursor.fetchall()[0]

    with volume_sample(migrated_database, free_kib=2 * 1024 * 1024):
        assert _check_database_health() is True
    output = capsys.readouterr().out
    assert output.count(f"size {size // 1024} KiB") == 1
    assert f"last table vacuum {vacuumed.isoformat(timespec='seconds')}" in output


def test_free_space_is_measured_on_the_servers_volume_or_fails_the_check_as_unavailable(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    with migrated_database.cursor() as cursor:
        cursor.execute("SELECT pg_read_file(%s, 0, 100, true)", [VOLUME_SAMPLE])
        (sample,) = cursor.fetchall()[0]

    assert _check_database_health() is bool(sample)
    output = capsys.readouterr().out
    if sample:
        _, free_kib = sample.split()
        assert f"server data volume free {int(free_kib) // 1024} MiB" in output
    else:
        assert "server data volume free unavailable" in output


def test_the_servers_bootstrap_role_reads_the_free_space_sample_its_data_directory_holds(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    sample = f"{VOLUME_SAMPLE}-proof"
    with migrated_database.cursor() as cursor:
        cursor.execute("SELECT rolsuper, current_setting('data_directory') FROM pg_roles WHERE rolname = current_user")
        superuser, data_directory = cursor.fetchall()[0]
        cursor.execute(
            "COPY (SELECT floor(extract(epoch FROM statement_timestamp()))::bigint || ' 2097152') "
            f"TO '{data_directory}/{sample}'"
        )
    assert superuser

    with patch.object(control_storage, "VOLUME_SAMPLE", sample):
        assert _check_database_health() is True

    assert "server data volume free 2048 MiB" in capsys.readouterr().out


def test_a_role_that_cannot_read_the_volume_sample_still_sees_vacuum_statistics_and_fails_the_check(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    _execute(migrated_database, "SET ROLE pg_read_all_data")
    try:
        assert _check_database_health() is False
    finally:
        _execute(migrated_database, "RESET ROLE")
    output = capsys.readouterr().out
    assert "server data volume free unavailable" in output
    assert "last table vacuum" in output


def test_unreadable_vacuum_statistics_preserve_the_backup_check(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=1))
    _execute(migrated_database, "REVOKE SELECT ON pg_catalog.pg_stat_user_tables FROM PUBLIC")
    _execute(migrated_database, "GRANT SELECT ON django_migrations TO pg_signal_backend")
    _execute(migrated_database, "SET ROLE pg_signal_backend")
    try:
        assert _check_database_health() is False
    finally:
        _execute(migrated_database, "RESET ROLE")
    output = capsys.readouterr().out
    assert "vacuum statistics unavailable" in output
    assert "OK    Control DB backup" in output


def test_a_recent_but_empty_dump_cannot_hide_a_stale_backup(
    migrated_database: BaseDatabaseWrapper, capsys: pytest.CaptureFixture[str]
) -> None:
    write_backup_artifact(timedelta(hours=MAX_BACKUP_AGE_HOURS + 12))
    write_backup_artifact(timedelta(hours=1)).write_bytes(b"")

    assert not _check_database_health()
    assert f"WARN  Control DB backup: the newest backup is {MAX_BACKUP_AGE_HOURS + 12} h old" in capsys.readouterr().out
