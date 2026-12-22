"""Control-DB backup engine: real ``pg_dump`` files + keep-last-N-days retention."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.db.migrations.recorder import MigrationRecorder
from psycopg2 import sql
from pytest_django import DjangoDbBlocker

from teatree.config.control_database import databases
from teatree.utils.django_db import backup
from teatree.utils.run import CommandFailedError, run_checked
from tests._backup_artifacts import backup_artifact
from tests.db_alias import private_databases
from tests.teatree_core._migration_graph import core_initial_migration

_LEGACY_SQLITE_BACKUP = "db-20200101-000000.sqlite3"


@pytest.fixture
def source(django_db_setup: None) -> backup.PostgresTarget:
    return backup.PostgresTarget.of(connection.settings_dict)


class TestArtifactTimestamp:
    def test_parses_embedded_utc_timestamp(self) -> None:
        parsed = backup.artifact_timestamp("db-20260115-093000.dump")
        assert parsed == datetime(2026, 1, 15, 9, 30, 0, tzinfo=UTC)

    @pytest.mark.parametrize("name", ["db.sqlite3", "notes.txt", "db-2026.dump", _LEGACY_SQLITE_BACKUP])
    def test_rejects_a_name_that_is_not_a_dump_artifact(self, name: str) -> None:
        assert backup.artifact_timestamp(name) is None


class TestPostgresTarget:
    def test_the_password_reaches_the_tools_through_the_environment_only(self) -> None:
        target = backup.PostgresTarget.of(
            {"NAME": "control", "HOST": "db", "PORT": 5432, "USER": "owner", "PASSWORD": "s3cret"}
        )

        assert target.arguments() == ["--host", "db", "--port", "5432", "--username", "owner", "--dbname", "control"]
        assert target.environment()["PGPASSWORD"] == "s3cret"

    def test_every_connection_option_django_connects_with_reaches_the_tools_as_a_libpq_variable(self) -> None:
        url = (
            "postgresql://owner:s3cret@db:5432/control"
            "?sslmode=verify-full&sslrootcert=/ca.pem&sslcert=/client.pem&sslkey=/client.key"
        )
        target = backup.PostgresTarget.of(databases(url, connect_timeout=7)["default"])

        environment = target.environment()

        expected = {
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/ca.pem",
            "PGSSLCERT": "/client.pem",
            "PGSSLKEY": "/client.key",
            "PGCONNECT_TIMEOUT": "7",
        }
        assert {name: environment.get(name) for name in expected} == expected


class TestCreateBackup:
    def test_dumps_the_database_with_its_applied_migrations(
        self, tmp_path: Path, source: backup.PostgresTarget
    ) -> None:
        now = datetime(2026, 1, 15, 9, 30, 0, tzinfo=UTC)

        dest = backup.create_backup(source=source, backup_dir=tmp_path / "backups", now=now)

        assert dest.name == "db-20260115-093000.dump"
        assert ("core", core_initial_migration()) in backup.dump_ledger(dest)

    def test_a_readable_migration_table_does_not_authorize_replacing_a_sound_copy(
        self, tmp_path: Path, source: backup.PostgresTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        destination = backup.publish_checked_dump(source, tmp_path / "backups" / "control.dump")
        previous = destination.read_bytes()
        ledger = backup.dump_ledger(destination)
        run_checked = backup.run_checked

        def truncate_after_dump(command: list[str], **kwargs):
            result = run_checked(command, **kwargs)
            if command[0] == "pg_dump":
                staged = Path(next(arg.removeprefix("--file=") for arg in command if arg.startswith("--file=")))
                with staged.open("r+b") as output:
                    output.truncate(staged.stat().st_size - 32)
                assert backup.dump_ledger(staged) == ledger
            return result

        monkeypatch.setattr(backup, "run_checked", truncate_after_dump)
        with pytest.raises(CommandFailedError):
            backup.publish_checked_dump(source, destination)
        assert destination.read_bytes() == previous
        assert list(destination.parent.iterdir()) == [destination]

    def test_two_publications_to_the_same_destination_each_finish_with_a_checked_dump(
        self, tmp_path: Path, source: backup.PostgresTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        destination = tmp_path / "backups" / "control.dump"
        replace = Path.replace
        finished: list[Path] = []

        def overlap(staged: Path, target: Path) -> Path:
            if target == destination:
                with monkeypatch.context() as nested:
                    nested.setattr(Path, "replace", replace)
                    finished.append(backup.publish_checked_dump(source, destination))
            return replace(staged, target)

        monkeypatch.setattr(Path, "replace", overlap)
        finished.append(backup.publish_checked_dump(source, destination))
        assert finished == [destination, destination]
        assert ("core", core_initial_migration()) in backup.dump_ledger(destination)
        assert list(destination.parent.iterdir()) == [destination]

    def test_leaves_no_partial_temp_file(self, tmp_path: Path, source: backup.PostgresTarget) -> None:
        backups = tmp_path / "backups"
        backup.create_backup(source=source, backup_dir=backups, now=datetime.now(tz=UTC))
        assert not list(backups.glob(".*.partial"))

    def test_refuses_to_publish_a_dump_that_holds_no_applied_migrations(
        self, tmp_path: Path, source: backup.PostgresTarget
    ) -> None:
        backups = tmp_path / "backups"
        maintenance_database = backup.PostgresTarget(
            name="postgres", host=source.host, port=source.port, user=source.user, password=source.password
        )

        with pytest.raises(RuntimeError, match="holds no applied migrations"):
            backup.create_backup(source=maintenance_database, backup_dir=backups, now=datetime.now(tz=UTC))

        assert list(backups.iterdir()) == []


# Each case cuts a private copy of the worker's migrated template, which the first one may have to build.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("django_db_setup")
class TestTheLedgerOfTheDumpedSchema:
    @pytest.mark.parametrize(
        "beside", ["aaa_beside", "zzz_beside"], ids=["sorting before the control schema", "sorting after it"]
    )
    def test_a_ledger_in_another_schema_is_read_only_when_that_schema_is_named(
        self, tmp_path: Path, django_db_blocker: DjangoDbBlocker, beside: str
    ) -> None:
        plant = sql.SQL(
            "CREATE SCHEMA {schema}; CREATE TABLE {ledger} (LIKE {control} INCLUDING ALL); "
            "INSERT INTO {ledger} (app, name, applied) VALUES ('beside', '0001_only', now())"
        ).format(
            schema=sql.Identifier(beside),
            ledger=sql.Identifier(beside, "django_migrations"),
            control=sql.Identifier(backup.CONTROL_SCHEMA, "django_migrations"),
        )
        with django_db_blocker.unblock(), private_databases() as new_alias:
            copy = connections[new_alias()]
            with copy.cursor() as cursor:
                cursor.execute(plant.as_string(cursor.cursor))
            applied = sorted(MigrationRecorder(copy).applied_migrations())

            dump = backup.create_backup(
                source=backup.PostgresTarget.of(copy.settings_dict), backup_dir=tmp_path, now=datetime.now(tz=UTC)
            )

        assert (backup.dump_ledger(dump), backup.dump_ledger(dump, schema=beside)) == (
            applied,
            [("beside", "0001_only")],
        )


class TestScriptRowCounts:
    def test_counts_each_copy_block_and_skips_schema_statements(self, tmp_path: Path) -> None:
        script = tmp_path / "restore.sql"
        script.write_text(
            "DROP TABLE IF EXISTS public.teatree_ticket;\n"
            "CREATE TABLE public.teatree_ticket (id integer);\n"
            "COPY public.teatree_ticket (id, note) FROM stdin;\n"
            "1\tfirst line\\nsecond line\n"
            "2\t\\N\n"
            "\\.\n"
            "COPY public.django_migrations (id, app, name, applied) FROM stdin;\n"
            "\\.\n",
            encoding="utf-8",
        )

        assert backup.script_row_counts(script) == {
            ("public", "teatree_ticket"): 2,
            ("public", "django_migrations"): 0,
        }


class TestExistingBackupsAndCadence:
    def test_newest_backup_at_returns_latest_embedded_stamp(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path, datetime(2026, 1, 10, 0, 0, 0, tzinfo=UTC))
        newest = datetime(2026, 1, 12, 6, 0, 0, tzinfo=UTC)
        backup_artifact(tmp_path, newest)
        assert backup.newest_backup_at(tmp_path) == newest

    def test_newest_backup_at_none_when_empty(self, tmp_path: Path) -> None:
        assert backup.newest_backup_at(tmp_path) is None

    def test_hours_since_last_backup(self, tmp_path: Path) -> None:
        stamp = datetime(2026, 1, 12, 0, 0, 0, tzinfo=UTC)
        backup_artifact(tmp_path, stamp)
        now = stamp + timedelta(hours=30)
        assert backup.hours_since_last_backup(tmp_path, now=now) == pytest.approx(30.0)

    def test_hours_since_last_backup_none_when_empty(self, tmp_path: Path) -> None:
        assert backup.hours_since_last_backup(tmp_path, now=datetime.now(tz=UTC)) is None

    def test_only_a_readable_published_dump_counts_towards_health(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 12, 12, 0, 0, tzinfo=UTC)
        verified = now - timedelta(hours=5)
        backup_artifact(tmp_path, verified)
        backup_artifact(tmp_path, now - timedelta(hours=4), body=b"invalid")
        backup_artifact(tmp_path, now - timedelta(hours=3), body=b"")
        backup_artifact(tmp_path, now + timedelta(hours=1))
        (tmp_path / "db-20260112-110000.dump").mkdir()
        (tmp_path / "db-20260132-110000.dump").write_bytes(b"PGDMP")

        assert backup.hours_since_last_backup(tmp_path, now=now) == 5
        assert len(backup.existing_backups(tmp_path)) == 5

    def test_a_published_dump_with_an_intact_header_and_truncated_data_is_excluded(
        self, tmp_path: Path, source: backup.PostgresTarget
    ) -> None:
        now = datetime(2026, 1, 12, 12, 0, 0, tzinfo=UTC)
        first = backup.create_backup(source=source, backup_dir=tmp_path, now=now - timedelta(hours=5))
        latest = backup_artifact(tmp_path, now - timedelta(hours=4), body=first.read_bytes())
        assert backup.hours_since_last_backup(tmp_path, now=now) == 4

        with latest.open("r+b") as output:
            output.truncate(latest.stat().st_size - 32)

        assert backup.hours_since_last_backup(tmp_path, now=now) == 5

    def test_an_unreadable_published_dump_is_read_once_until_the_file_changes(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 12, 12, 0, 0, tzinfo=UTC)
        backup_artifact(tmp_path, now - timedelta(hours=5))
        rejected = backup_artifact(tmp_path, now - timedelta(hours=4), body=b"PGDMP truncated")
        archive_reads: list[str] = []

        def counted(command: list[str], *, timeout: float) -> CompletedProcess[str]:
            archive_reads.append(command[-1])
            return run_checked(command, timeout=timeout)

        with patch.object(backup, "run_checked", counted):
            assert backup.hours_since_last_backup(tmp_path, now=now) == 5
            assert backup.hours_since_last_backup(tmp_path, now=now) == 5
            assert archive_reads.count(str(rejected)) == 1

            backup_artifact(tmp_path, now - timedelta(hours=4))
            assert backup.hours_since_last_backup(tmp_path, now=now) == 4

    def test_existing_backups_ignores_foreign_files(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path, datetime(2026, 1, 12, 0, 0, 0, tzinfo=UTC))
        (tmp_path / _LEGACY_SQLITE_BACKUP).write_bytes(b"legacy")
        (tmp_path / "README.txt").write_text("hi")
        assert [p.name for p in backup.existing_backups(tmp_path)] == ["db-20260112-000000.dump"]


class TestPruneExpired:
    def test_deletes_older_than_retention_keeps_recent(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 20, 0, 0, 0, tzinfo=UTC)
        old = backup_artifact(tmp_path, now - timedelta(days=10))
        recent = backup_artifact(tmp_path, now - timedelta(days=2))

        pruned = backup.prune_expired(backup_dir=tmp_path, retention_days=7, now=now)

        assert pruned == [old]
        assert not old.exists()
        assert recent.exists()

    def test_never_touches_a_foreign_file(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 20, 0, 0, 0, tzinfo=UTC)
        backup_artifact(tmp_path, now - timedelta(days=99))
        legacy = tmp_path / _LEGACY_SQLITE_BACKUP
        legacy.write_bytes(b"legacy")

        backup.prune_expired(backup_dir=tmp_path, retention_days=7, now=now)

        assert legacy.exists()


class TestRunBackup:
    def test_creates_and_prunes_in_one_pass(self, tmp_path: Path, source: backup.PostgresTarget) -> None:
        backups = tmp_path / "backups"
        now = datetime(2026, 1, 20, 0, 0, 0, tzinfo=UTC)
        expired = backup_artifact(backups, now - timedelta(days=30))

        result = backup.run_backup(retention_days=7, backup_dir=backups, source=source, now=now)

        assert result.created is not None
        assert ("core", core_initial_migration()) in backup.dump_ledger(result.created)
        assert result.pruned == [expired]
        assert not expired.exists()
        assert result.skipped_reason is None

    def test_a_dump_that_fails_is_not_published_and_prunes_nothing(
        self, tmp_path: Path, source: backup.PostgresTarget
    ) -> None:
        backups = tmp_path / "backups"
        now = datetime(2026, 1, 20, 0, 0, 0, tzinfo=UTC)
        older = backup_artifact(backups, now - timedelta(days=30))
        absent_database = backup.PostgresTarget(
            name="a_database_nobody_created",
            host=source.host,
            port=source.port,
            user=source.user,
            password=source.password,
        )

        with pytest.raises(CommandFailedError):
            backup.run_backup(retention_days=7, backup_dir=backups, source=absent_database, now=now)

        assert sorted(path.name for path in backups.iterdir()) == [older.name]

    def test_skips_the_dump_when_no_database_is_configured_but_still_prunes(self, tmp_path: Path) -> None:
        backups = tmp_path / "backups"
        now = datetime(2026, 1, 20, 0, 0, 0, tzinfo=UTC)
        expired = backup_artifact(backups, now - timedelta(days=30))

        result = backup.run_backup(retention_days=7, backup_dir=backups, source=backup.PostgresTarget(name=""), now=now)

        assert result.created is None
        assert result.skipped_reason is not None
        assert result.pruned == [expired]
        assert not expired.exists()
