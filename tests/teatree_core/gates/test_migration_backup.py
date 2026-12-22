"""The control database is migrated only behind a checked copy of it as it was before."""

import ast
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import patch

import psycopg2
import pytest
from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.recorder import MigrationRecorder
from django.test import override_settings

import teatree
from teatree.cli.admin import _ensure_migrated
from teatree.core.gates.schema_guard import SelfDbMigrationError, migrate_self_db
from teatree.loop.mechanical_db_backup import run_db_backup
from teatree.utils.django_db import backup
from teatree.utils.django_db.backup import (
    ControlDbRecovery,
    ControlDbRestoreError,
    PostgresTarget,
    dump_ledger,
    publish_checked_dump,
)
from teatree.utils.run import CommandFailedError
from tests.teatree_core.conftest import SchemaGuardAlias

ENGINE = "teatree.utils.django_db.backup"
_PROBE_APP = "restore_probe"
_MIGRATION = "from django.db import migrations\nclass Migration(migrations.Migration):\n"


@dataclass(frozen=True)
class PendingDb:
    """A control database at head, plus one app whose second migration is still to apply."""

    alias: str
    label: str
    backups: Path

    def applied(self) -> list[str]:
        recorder = MigrationRecorder(connections[self.alias])
        return sorted(name for app, name in recorder.applied_migrations() if app == self.label)

    def copies(self) -> list[Path]:
        return sorted(self.backups.glob("pre-migrate-*.dump")) if self.backups.is_dir() else []

    def ledger_in(self, copy: Path) -> list[str]:
        return [name for app, name in dump_ledger(copy) if app == self.label]


@pytest.fixture
def pending_db(
    schema_guard_alias: SchemaGuardAlias, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PendingDb]:
    alias = schema_guard_alias.register_current()
    label = f"copy_first_{uuid.uuid4().hex}"
    migrations = tmp_path / label / "migrations"
    migrations.mkdir(parents=True)
    (tmp_path / label / "__init__.py").touch()
    (migrations / "__init__.py").touch()
    (migrations / "0001_initial.py").write_text(f"{_MIGRATION}    initial = True\n    operations = []\n")
    (migrations / "0002_child.py").write_text(
        f"{_MIGRATION}    dependencies = [({label!r}, '0001_initial')]\n    operations = []\n"
    )
    (migrations / "max_migration.txt").write_text("0002_child\n")
    MigrationRecorder(connections[alias]).record_applied(label, "0001_initial")
    monkeypatch.syspath_prepend(tmp_path)
    backups = tmp_path / "backups"
    with (
        override_settings(INSTALLED_APPS=[*settings.INSTALLED_APPS, label]),
        patch(f"{ENGINE}.default_backup_dir", return_value=backups),
    ):
        yield PendingDb(alias, label, backups)


def _copy_named(directory: Path, minute: int, *, release: str, state: str) -> Path:
    """A pre-migration copy by name alone: taken at *minute*, for one release, from one ledger state."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"pre-migrate-20261126-{minute:06d}-000000-{release * 12}-{state * 12}.dump"
    path.write_bytes(b"copy")
    return path


class TestMigratingBehindACheckedCopy:
    def test_the_copy_holds_the_database_as_it_was_before_the_migration(self, pending_db: PendingDb) -> None:
        reported: list[str] = []

        migrate_self_db(pending_db.alias, report=reported.append)

        [copy] = pending_db.copies()
        assert pending_db.ledger_in(copy) == ["0001_initial"]
        assert pending_db.applied() == ["0001_initial", "0002_child"]
        assert any(str(copy) in line for line in reported)

    def test_nothing_is_migrated_when_the_copy_cannot_be_written(self, pending_db: PendingDb) -> None:
        pending_db.backups.write_text("a file where the folder belongs")

        with pytest.raises(SelfDbMigrationError, match="Nothing was migrated"):
            migrate_self_db(pending_db.alias)

        assert pending_db.applied() == ["0001_initial"]

    def test_nothing_is_migrated_when_the_copy_cannot_be_read_back(self, pending_db: PendingDb) -> None:
        with (
            patch(f"{ENGINE}.run_checked", side_effect=_pg_restore_that_cannot_read(backup.run_checked)),
            pytest.raises(SelfDbMigrationError, match="Nothing was migrated"),
        ):
            migrate_self_db(pending_db.alias)

        assert pending_db.applied() == ["0001_initial"]
        assert pending_db.copies() == []

    def test_nothing_is_migrated_when_the_copy_holds_other_migration_rows(self, pending_db: PendingDb) -> None:
        read_ledger = backup.dump_ledger

        def ledger_without_the_pending_app(dump: Path) -> list[tuple[str, str]]:
            return [(app, name) for app, name in read_ledger(dump) if app != pending_db.label]

        with (
            patch(f"{ENGINE}.dump_ledger", side_effect=ledger_without_the_pending_app),
            pytest.raises(SelfDbMigrationError, match="Nothing was migrated"),
        ):
            migrate_self_db(pending_db.alias)

        assert pending_db.applied() == ["0001_initial"]
        assert pending_db.copies() == []

    def test_a_retry_with_another_ledger_leaves_the_previous_checked_copy_in_place(self, pending_db: PendingDb) -> None:
        database = connections[pending_db.alias]
        recovery = ControlDbRecovery(pending_db.backups)
        stamp = backup.datetime.now(tz=backup.UTC)
        with patch(f"{ENGINE}.datetime", wraps=backup.datetime) as clock:
            clock.now.return_value = stamp
            previous = recovery.copy_before_migrating(database)
            assert previous is not None
            expected = previous.read_bytes()
            with (
                patch(f"{ENGINE}.dump_ledger", return_value=[("unrelated", "0001")]),
                pytest.raises(backup.PreMigrationBackupError, match="applied migrations"),
            ):
                recovery.copy_before_migrating(database)
        assert previous.read_bytes() == expected
        assert pending_db.copies() == [previous]

    def test_a_migration_never_leaves_more_than_ten_copies(self, pending_db: PendingDb) -> None:
        older = [_copy_named(pending_db.backups, minute, release=f"{minute:x}", state="0") for minute in range(10)]

        migrate_self_db(pending_db.alias)

        assert len(pending_db.copies()) == 10
        assert older[0] not in pending_db.copies()
        assert older[1] in pending_db.copies()

    def test_a_database_with_nothing_pending_takes_no_copy(self, pending_db: PendingDb) -> None:
        migrate_self_db(pending_db.alias)
        taken = pending_db.copies()

        assert migrate_self_db(pending_db.alias) == []
        assert pending_db.copies() == taken

    def test_a_database_with_nothing_in_it_needs_no_copy(
        self, schema_guard_alias: SchemaGuardAlias, tmp_path: Path
    ) -> None:
        alias = schema_guard_alias.register_current()
        with connections[alias].cursor() as cursor:
            cursor.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")

        assert ControlDbRecovery(tmp_path / "backups").copy_before_migrating(connections[alias]) is None


class TestRetention:
    def test_an_eleventh_copy_pushes_out_the_oldest(self, tmp_path: Path) -> None:
        made = [_copy_named(tmp_path, minute, release=f"{minute:x}", state="0") for minute in range(11)]
        daily = tmp_path / "db-20260101-000000.dump"
        daily.write_bytes(b"daily")

        ControlDbRecovery(tmp_path).prune_migration_copies()

        assert sorted(tmp_path.glob("pre-migrate-*.dump")) == made[1:]
        assert daily.exists()

    def test_failing_restarts_never_push_out_the_way_back_from_the_latest_release(self, tmp_path: Path) -> None:
        for minute in range(3):
            _copy_named(tmp_path, minute, release="a", state=str(minute))
        started_from = _copy_named(tmp_path, 10, release="b", state="4")
        retries = [_copy_named(tmp_path, 11 + attempt, release="b", state="5") for attempt in range(15)]

        ControlDbRecovery(tmp_path).prune_migration_copies()

        assert sorted(tmp_path.glob("pre-migrate-*.dump")) == [started_from, *retries[-9:]]

    def test_after_a_restore_the_newer_copy_of_the_starting_state_is_the_way_back(self, tmp_path: Path) -> None:
        _copy_named(tmp_path, 1, release="b", state="4")
        _copy_named(tmp_path, 2, release="b", state="5")
        deployed_again = _copy_named(tmp_path, 3, release="b", state="4")
        retries = [_copy_named(tmp_path, 4 + attempt, release="b", state="5") for attempt in range(12)]

        ControlDbRecovery(tmp_path).prune_migration_copies()

        assert sorted(tmp_path.glob("pre-migrate-*.dump")) == [deployed_again, *retries[-9:]]


def _pg_restore_that_cannot_read(real: Callable[..., CompletedProcess[str]]) -> Callable[..., CompletedProcess[str]]:
    def run(command: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if command[0] == "pg_restore":
            raise CommandFailedError(command, 1, "", "pg_restore: error: unexpected end of file")
        return real(command, **kwargs)

    return run


@dataclass(frozen=True)
class RestorableDb:
    """A control database holding ``after``, plus a checked dump of it as it was when it held ``before``."""

    database: BaseDatabaseWrapper
    copy: Path
    backups: Path

    def restore(self) -> Path | None:
        return ControlDbRecovery(self.backups).restore(self.copy, database=self.database)

    def note(self) -> str:
        with self.database.cursor() as cursor:
            cursor.execute("SELECT body FROM note")
            return cursor.fetchone()[0]

    def applied_probe_migrations(self) -> list[str]:
        applied = MigrationRecorder(self.database).applied_migrations()
        return sorted(name for app, name in applied if app == _PROBE_APP)


def _hold_note(database: BaseDatabaseWrapper, body: str) -> None:
    with database.cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS note (body text)")
        cursor.execute("DELETE FROM note")
        cursor.execute("INSERT INTO note VALUES (%s)", [body])


_COUNT_EVERY_TABLE = """
    SELECT table_name, (xpath('/row/c/text()', query_to_xml(
        format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text::int
    FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
"""


def _row_counts(database: BaseDatabaseWrapper) -> dict[str, int]:
    with database.cursor() as cursor:
        cursor.execute(_COUNT_EVERY_TABLE)
        return dict(cursor.fetchall())


def _open_session(database: BaseDatabaseWrapper) -> psycopg2.extensions.connection:
    target = database.settings_dict
    return psycopg2.connect(
        dbname=target["NAME"],
        user=target["USER"],
        password=target["PASSWORD"],
        host=target["HOST"],
        port=target["PORT"],
    )


class TestRestore:
    @pytest.fixture
    def installed(self, schema_guard_alias: SchemaGuardAlias, tmp_path: Path) -> RestorableDb:
        database = connections[schema_guard_alias.register_current()]
        _hold_note(database, "before")
        copy = publish_checked_dump(PostgresTarget.of(database.settings_dict), tmp_path / "copy.dump")
        _hold_note(database, "after")
        MigrationRecorder(database).record_applied(_PROBE_APP, "0002_after")
        return RestorableDb(database, copy, tmp_path / "backups")

    def test_it_brings_back_the_copy_and_keeps_the_replaced_database(self, installed: RestorableDb) -> None:
        replaced = installed.restore()

        assert installed.note() == "before"
        assert installed.applied_probe_migrations() == []
        assert replaced is not None
        assert replaced.parent == installed.backups
        assert (_PROBE_APP, "0002_after") in dump_ledger(replaced)

    def test_it_removes_what_a_later_migration_created_so_the_next_migrate_can_create_it_again(
        self, installed: RestorableDb
    ) -> None:
        with installed.database.cursor() as cursor:
            cursor.execute("CREATE TABLE added_by_the_later_migration (id serial PRIMARY KEY)")
            cursor.execute("CREATE FUNCTION added_by_the_later_migration() RETURNS int LANGUAGE sql AS 'SELECT 1'")

        installed.restore()

        with installed.database.cursor() as cursor:
            cursor.execute("CREATE TABLE added_by_the_later_migration (id serial PRIMARY KEY)")
            cursor.execute("CREATE FUNCTION added_by_the_later_migration() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        assert installed.note() == "before"

    @pytest.mark.django_db
    def test_it_restores_the_backup_loops_dump_into_an_empty_database_with_every_table_count_equal(
        self, schema_guard_alias: SchemaGuardAlias, tmp_path: Path
    ) -> None:
        backups = tmp_path / "backups"
        run_db_backup({"backup_dir": str(backups)})
        [dump] = backups.glob("db-*.dump")
        empty = connections[schema_guard_alias.register_current()]
        with empty.cursor() as cursor:
            cursor.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")

        replaced = ControlDbRecovery(backups).restore(dump, database=empty)

        assert replaced is None
        assert _row_counts(empty) == _row_counts(connections[DEFAULT_DB_ALIAS])

    def test_it_changes_nothing_while_another_session_has_the_database_open(self, installed: RestorableDb) -> None:
        other = _open_session(installed.database)
        try:
            with pytest.raises(ControlDbRestoreError, match="open session"):
                installed.restore()
        finally:
            other.close()

        assert installed.note() == "after"
        assert not installed.backups.exists()

    def test_it_changes_nothing_for_a_file_that_is_not_a_sound_copy(
        self, installed: RestorableDb, tmp_path: Path
    ) -> None:
        damaged = tmp_path / "damaged.dump"
        damaged.write_bytes(b"not a dump")

        with pytest.raises(ControlDbRestoreError, match="cannot be read as a dump"):
            ControlDbRecovery(installed.backups).restore(damaged, database=installed.database)

        assert installed.note() == "after"

    def test_a_write_error_while_keeping_what_is_replaced_refuses_the_restore(self, installed: RestorableDb) -> None:
        installed.backups.write_text("a file where the folder belongs")

        with pytest.raises(ControlDbRestoreError, match="was not replaced"):
            installed.restore()

        assert installed.note() == "after"

    def test_the_command_changes_nothing_without_yes(self, tmp_path: Path) -> None:
        not_a_dump = tmp_path / "not-a-dump.dump"
        not_a_dump.write_bytes(b"not a dump")

        with pytest.raises(CommandError, match="--yes"):
            call_command("db_restore", str(not_a_dump))


#: Every file outside ``db migrate`` that names Django's ``migrate`` in a call or an argument list, and why it may.
_RAW_MIGRATE_ALLOWED = {
    "cli/admin.py": "only creates the tables of unmigrated apps, after migrate_self_db applied the migrations",
    "cli/django_groups.py": "the help row of the db group",
    "core/gates/schema_guard.py": "the one home: migrate_self_db",
    "hooks/self_rescue.py": "names the commands a session may run, and runs none",
    "agent_sandbox/slot_tests.py": "a ticket checkout's own test database",
    "boot/boot_converge.py": "the name of the init step, which runs `db migrate`",
    "config/database_row.py": "the arguments of the migrate a ticket's copy of its product database gets",
    "utils/django_db/importer.py": "a worktree's product database",
}


def _names_raw_migrate(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            items: list[ast.expr] = node.args
        elif isinstance(node, ast.List | ast.Tuple):
            items = node.elts
        else:
            continue
        words = [item.value if isinstance(item, ast.Constant) else None for item in items]
        if {"--check", "--plan"} & {word for word in words if isinstance(word, str)}:
            continue
        if any(word == "migrate" and words[max(at - 1, 0) : at] != ["db"] for at, word in enumerate(words)):
            return True
    return False


class TestOnePathMigratesTheControlDatabase:
    def test_no_new_path_migrates_without_going_through_migrate_self_db(self) -> None:
        source = Path(teatree.__file__).parent
        found = {
            path.relative_to(source).as_posix()
            for path in source.rglob("*.py")
            if "migrations" not in path.parts and _names_raw_migrate(ast.parse(path.read_text(encoding="utf-8")))
        }

        assert found == set(_RAW_MIGRATE_ALLOWED)

    def test_the_admin_launcher_migrates_nothing_when_the_guarded_migrate_refuses(self) -> None:
        with (
            patch("teatree.core.gates.schema_guard.migrate_self_db", side_effect=SelfDbMigrationError("refused")),
            patch("django.core.management.call_command") as raw,
            pytest.raises(SelfDbMigrationError),
        ):
            _ensure_migrated()

        raw.assert_not_called()
