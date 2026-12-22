"""Control-DB backup engine — timestamped ``pg_dump`` files + keep-last-N-days retention.

An unattended, periodic backup of teatree's OWN control DB. This module is the single
engine three callers drive so the CLI and the loop can never diverge:

* the ``db_backup`` management command (:mod:`teatree.core.management.commands.db_backup`)
    — the manual/CLI entry point;
* the ``db_backup`` mini-loop's scanner (:mod:`teatree.loop.scanners.db_backup`)
    — cadence-gates on the newest artifact's OWN embedded timestamp, so no new
    model row / marker is needed;
* the ``run_db_backup`` mechanical handler (:mod:`teatree.loop.mechanical_db_backup`)
    — runs the actual dump + prune when the scanner flags a due backup.

The same engine takes the copy a migration waits for: :class:`ControlDbRecovery`, called by
:func:`teatree.core.gates.schema_guard.migrate_self_db` for the copy and by ``db_restore`` for the way back.

Before publication, ``pg_restore`` reads the whole archive and its migration ledger must contain applied
migrations. A pre-migration copy must also match the live ledger. The database password reaches the tools
through ``PGPASSWORD``.
"""

import hashlib
import logging
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from psycopg2 import sql

from teatree.path_helpers import get_data_dir
from teatree.utils.env import environ
from teatree.utils.libpq import LIBPQ_ENVIRONMENT
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_checked

logger = logging.getLogger(__name__)

BACKUP_DIR_NAMESPACE = "backups"
DB_BACKUP_RETENTION_DAYS = 7
MAX_BACKUP_AGE_HOURS = 36

#: ``strftime``/``strptime`` format for the UTC timestamp embedded in each
#: artifact's name — lexically sortable so ``max(glob)`` is the newest backup.
_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"

#: Glob + strict parse for a backup artifact. The strict regex is the retention
#: pass's safety net: a file that is NOT a ``db-<ts>.dump`` artifact never parses to a
#: timestamp, so it is never pruned — retention only ever deletes files this engine created.
_BACKUP_GLOB = "db-*.dump"
_BACKUP_RE = re.compile(r"^db-(\d{8}-\d{6})\.dump$")

#: Pre-migration copies have their own name family, which the daily retention never matches.
_PRE_MIGRATION_GLOB = "pre-migrate-*.dump"
_PRE_MIGRATION_RE = re.compile(
    r"^pre-migrate-\d{8}-\d{6}-\d{6}-(?P<release>[0-9a-f]{12})-(?P<state>[0-9a-f]{12})\.dump$"
)
#: The most pre-migration copies that exist at any time.
PRE_MIGRATION_COPIES_KEPT = 10

DUMP_TIMEOUT_SECONDS = 3600
CHECK_TIMEOUT_SECONDS = 300
_VERSION_MISMATCH = "server version mismatch"
_LEDGER_COPY = re.compile(r"^COPY \S*django_migrations \(.*\) FROM stdin;$")
_LEDGER_END = "\\."
_DATA_COPY = re.compile(r"^COPY (?P<schema>\w+)\.(?P<table>\w+) \(.*\) FROM stdin;$")
_LEDGER_FIELDS = 4
#: The schema the control DB's tables and migration ledger live in: a restore replaces it, a check reads its ledger.
CONTROL_SCHEMA = "public"
_CLEAR_CONTROL_SCHEMA = f"DROP SCHEMA IF EXISTS {CONTROL_SCHEMA} CASCADE; CREATE SCHEMA {CONTROL_SCHEMA}"


class PreMigrationBackupError(RuntimeError):
    """No checked copy of the database exists, so it must not be migrated."""


class ControlDbRestoreError(RuntimeError):
    """The control DB was not replaced, or what replaced it does not check out."""


@dataclass(frozen=True, slots=True)
class PostgresTarget:
    """The database a ``pg_dump`` / ``pg_restore`` run addresses, taken from a Django connection's settings."""

    name: str
    host: str = ""
    port: str = ""
    user: str = ""
    password: str = ""
    libpq_environment: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, settings_dict: Mapping[str, object]) -> "PostgresTarget":
        options = settings_dict.get("OPTIONS")
        connection_options = options if isinstance(options, Mapping) else {}
        return cls(
            name=str(settings_dict.get("NAME") or ""),
            host=str(settings_dict.get("HOST") or ""),
            port=str(settings_dict.get("PORT") or ""),
            user=str(settings_dict.get("USER") or ""),
            password=str(settings_dict.get("PASSWORD") or ""),
            libpq_environment={
                LIBPQ_ENVIRONMENT[key]: str(value)
                for key, value in connection_options.items()
                if key in LIBPQ_ENVIRONMENT
            },
        )

    def arguments(self) -> list[str]:
        pairs = (("--host", self.host), ("--port", self.port), ("--username", self.user), ("--dbname", self.name))
        return [part for flag, value in pairs if value for part in (flag, value)]

    def environment(self) -> dict[str, str]:
        extra = {"PGPASSWORD": self.password, **self.libpq_environment}
        return {**environ(), **{name: value for name, value in extra.items() if value}}


@dataclass(frozen=True, slots=True)
class BackupResult:
    """The outcome of one :func:`run_backup` pass.

    ``created`` is the new artifact (``None`` when the pass was skipped — e.g. no database is
    configured). ``pruned`` lists the retention-expired artifacts removed this pass.
    ``skipped_reason`` records why a pass produced no artifact so the caller can log it without guessing.
    """

    created: Path | None = None
    pruned: list[Path] = field(default_factory=list)
    skipped_reason: str | None = None


def default_backup_dir() -> Path:
    """The canonical backup dir (``<data_dir>/backups``), created if absent."""
    return get_data_dir(BACKUP_DIR_NAMESPACE)


def artifact_timestamp(name: str) -> datetime | None:
    """Parse the UTC timestamp a backup artifact's *name* embeds, or ``None``.

    ``None`` for any name that is not a ``db-<YYYYMMDD-HHMMSS>.dump`` artifact,
    so a foreign file in the dir is transparent to cadence + retention.
    """
    match = _BACKUP_RE.match(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def existing_backups(backup_dir: Path) -> list[Path]:
    """Every parseable backup artifact in *backup_dir*, newest last (name-sorted)."""
    if not backup_dir.is_dir():
        return []
    # iterdir, not glob: glob reads an unreadable directory as empty, which looks like no backup was ever taken.
    artifacts = [p for p in backup_dir.iterdir() if p.match(_BACKUP_GLOB) and artifact_timestamp(p.name) is not None]
    return sorted(artifacts, key=lambda p: p.name)


@dataclass(frozen=True, slots=True)
class BackupArtifact:
    at: datetime
    size: int

    def age_hours(self, now: datetime) -> float:
        return (now - self.at).total_seconds() / 3600.0

    def stale(self, now: datetime) -> bool:
        return self.age_hours(now) > MAX_BACKUP_AGE_HOURS

    @classmethod
    def latest(cls, backup_dir: Path, *, now: datetime, allow_older: bool = True) -> "BackupArtifact | None":
        for path in reversed(existing_backups(backup_dir)):
            at = artifact_timestamp(path.name)
            if at is None or at > now:
                continue
            artifact = cls._read(path, at=at)
            if artifact is not None or not allow_older:
                return artifact
        return None

    @classmethod
    def _read(cls, path: Path, *, at: datetime) -> "BackupArtifact | None":
        try:
            metadata = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(metadata.st_mode) or not metadata.st_size:
                return None
            identity = _archive_identity(metadata)
            if _published_archive_is_readable(path, identity) and (
                _archive_identity(path.stat(follow_symlinks=False)) == identity
            ):
                return cls(at=at, size=metadata.st_size)
        except OSError:
            return None
        return None


def _archive_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_ctime_ns


def _verify_archive(path: Path) -> None:
    run_checked(["pg_restore", "--exit-on-error", f"--file={os.devnull}", str(path)], timeout=CHECK_TIMEOUT_SECONDS)


@lru_cache(maxsize=16)
def _published_archive_is_readable(path: Path, _identity: tuple[int, int, int, int]) -> bool:
    try:
        _verify_archive(path)
    except (CommandFailedError, OSError, TimeoutExpired):
        return False
    return True


def newest_backup_at(backup_dir: Path) -> datetime | None:
    artifact = BackupArtifact.latest(backup_dir, now=datetime.now(UTC))
    return artifact.at if artifact is not None else None


def hours_since_last_backup(backup_dir: Path, *, now: datetime) -> float | None:
    artifact = BackupArtifact.latest(backup_dir, now=now)
    return artifact.age_hours(now) if artifact is not None else None


def _tool_failure(failed: CommandFailedError | OSError) -> str:
    if isinstance(failed, CommandFailedError) and _VERSION_MISMATCH in failed.stderr:
        return (
            "the pg_dump on this host is older than the database server, which it refuses to dump "
            f"({failed.stderr.strip().splitlines()[-1] if failed.stderr.strip() else _VERSION_MISMATCH})"
        )
    return str(failed)


def dump_ledger(dump: Path, *, schema: str = CONTROL_SCHEMA) -> list[tuple[str, str]]:
    """The ``(app, name)`` rows of *schema*'s ``django_migrations`` table inside *dump*, sorted.

    ``pg_restore --table`` alone matches the table in every schema, so the schema is named too.
    Raises :class:`~teatree.utils.run.CommandFailedError` when ``pg_restore`` cannot read the file.
    """
    data = run_checked(
        ["pg_restore", "--data-only", f"--schema={schema}", "--table=django_migrations", "--file=-", str(dump)],
        timeout=CHECK_TIMEOUT_SECONDS,
    ).stdout
    rows: list[tuple[str, str]] = []
    inside = False
    for line in data.splitlines():
        if inside and line == _LEDGER_END:
            break
        if inside and (fields := line.split("\t")) and len(fields) == _LEDGER_FIELDS:
            rows.append((fields[1], fields[2]))
        inside = inside or bool(_LEDGER_COPY.match(line))
    return sorted(rows)


def script_row_counts(script: Path) -> dict[tuple[str, str], int]:
    """Rows per ``(schema, table)`` a plain restore script loads, counted from its ``COPY`` blocks."""
    counts: dict[tuple[str, str], int] = {}
    table: tuple[str, str] | None = None
    with script.open(encoding="utf-8") as lines:
        for line in lines:
            if table is not None:
                if line.rstrip("\n") == _LEDGER_END:
                    table = None
                else:
                    counts[table] += 1
            elif match := _DATA_COPY.match(line.rstrip("\n")):
                table = (match["schema"], match["table"])
                counts[table] = 0
    return counts


def publish_checked_dump(
    target: PostgresTarget, destination: Path, *, expected_migrations: list[tuple[str, str]] | None = None
) -> Path:
    """``pg_dump`` *target* into *destination*, published only once ``pg_restore`` can read it back.

    The dump is written to a temp sibling and atomically renamed into place so a concurrent reader
    (or a same-second re-run) never observes a partial file.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=f".{destination.name}-") as staging:
        partial = Path(staging) / destination.name
        run_checked(
            ["pg_dump", "--format=custom", "--no-owner", "--no-privileges", f"--file={partial}", *target.arguments()],
            env=target.environment(),
            timeout=DUMP_TIMEOUT_SECONDS,
        )
        applied = dump_ledger(partial)
        if not applied:
            message = f"refusing to publish {destination.name}: it holds no applied migrations"
            raise RuntimeError(message)
        if expected_migrations is not None and applied != expected_migrations:
            message = f"the copy of {target.name} does not hold the applied migrations of the database"
            raise PreMigrationBackupError(message)
        _verify_archive(partial)
        partial.replace(destination)
    return destination


def create_backup(*, source: PostgresTarget, backup_dir: Path, now: datetime) -> Path:
    """Dump *source* into *backup_dir* as ``db-<now>.dump`` and return the path."""
    return publish_checked_dump(source, backup_dir / f"db-{now.strftime(_TIMESTAMP_FORMAT)}.dump")


def prune_expired(*, backup_dir: Path, retention_days: int, now: datetime) -> list[Path]:
    """Delete artifacts older than *retention_days* and return the removed paths.

    Age is read from each artifact's OWN embedded timestamp (not filesystem
    mtime), so pruning is deterministic and testable. A non-parseable file is
    never touched. ``retention_days`` is trusted to be positive — the config
    parser fails a non-positive value SAFE to the default before it reaches here.
    """
    cutoff = now - timedelta(days=retention_days)
    pruned: list[Path] = []
    for artifact in existing_backups(backup_dir):
        stamp = artifact_timestamp(artifact.name)
        if stamp is not None and stamp < cutoff:
            artifact.unlink(missing_ok=True)
            pruned.append(artifact)
    return pruned


@dataclass(frozen=True, slots=True)
class ControlDbRecovery:
    """The way back from a migration: the checked copy taken before it, and the restore of a copy."""

    backup_dir: Path | None = None

    def _directory(self) -> Path:
        return self.backup_dir if self.backup_dir is not None else default_backup_dir()

    def copy_before_migrating(self, database: BaseDatabaseWrapper) -> Path | None:
        """Dump *database* and check the dump, before a migration changes it.

        ``None`` when there is nothing to lose: a database without a table. Anything else that
        keeps a checked copy from existing raises :class:`PreMigrationBackupError`.
        """
        if database.vendor != "postgresql":
            message = f"only a PostgreSQL control DB can be copied, not {database.vendor}"
            raise PreMigrationBackupError(message)
        target = PostgresTarget.of(database.settings_dict)
        try:
            if not database.introspection.table_names():
                return None
            applied = sorted(MigrationRecorder(database).applied_migrations())
            release = self._digest(sorted(MigrationLoader(database).graph.leaf_nodes()))
            stamp = datetime.now(tz=UTC).strftime(f"{_TIMESTAMP_FORMAT}-%f")
            name = f"pre-migrate-{stamp}-{release}-{self._digest(applied)}.dump"
            copy = publish_checked_dump(target, self._directory() / name, expected_migrations=applied)
            self.prune_migration_copies()
        except CommandFailedError as failed:
            message = f"no checked copy of {target.name} could be made: {_tool_failure(failed)}"
            raise PreMigrationBackupError(message) from failed
        except (OSError, RuntimeError, DatabaseError) as failed:
            message = f"no checked copy of {target.name} could be made: {failed.__class__.__name__}: {failed}"
            raise PreMigrationBackupError(message) from failed
        return copy

    def prune_migration_copies(self) -> list[Path]:
        """Keep at most ``PRE_MIGRATION_COPIES_KEPT`` copies and return the removed paths.

        Held first is the way back from the latest release, the newest copy of the ledger state that release
        started from: retries of a migration that keeps failing would otherwise push it out. The rest are the newest.
        """
        found = [
            (match["release"], match["state"], path)
            for path in sorted(self._directory().glob(_PRE_MIGRATION_GLOB), key=lambda path: path.name)
            if (match := _PRE_MIGRATION_RE.match(path.name))
        ]
        if not found:
            return []
        latest = found[-1][0]
        started_from = next(state for release, state, _path in found if release == latest)
        way_back = [path for release, state, path in found if (release, state) == (latest, started_from)][-1]
        in_order_held = [way_back, *(path for _release, _state, path in reversed(found) if path != way_back)]
        pruned = in_order_held[PRE_MIGRATION_COPIES_KEPT:]
        for path in pruned:
            path.unlink(missing_ok=True)
        return pruned

    def restore(self, backup: Path, *, database: BaseDatabaseWrapper | None = None) -> Path | None:
        """Put *backup* in place of the control DB; return the dump that keeps what it replaced, if any."""
        wrapper = database if database is not None else connections[DEFAULT_DB_ALIAS]
        if not backup.is_file():
            message = f"there is no backup file at {backup}"
            raise ControlDbRestoreError(message)
        try:
            expected = dump_ledger(backup)
        except CommandFailedError as failed:
            message = f"{backup} cannot be read as a dump: {_tool_failure(failed)}"
            raise ControlDbRestoreError(message) from failed
        if not expected:
            message = f"{backup} is not a sound copy of a control DB: it holds no applied migrations"
            raise ControlDbRestoreError(message)
        target = PostgresTarget.of(wrapper.settings_dict)
        if (others := self._other_sessions(wrapper)) > 0:
            message = (
                f"{target.name} has {others} other open session(s); "
                "stop every process that uses it, then run this again"
            )
            raise ControlDbRestoreError(message)
        replaced = self._keep_replaced(wrapper, target)
        try:
            loaded = self._restore_over(backup, target)
        except (CommandFailedError, OSError) as failed:
            message = f"the control DB was not replaced: {_tool_failure(failed)}"
            raise ControlDbRestoreError(message) from failed
        wrapper.close()
        if sorted(MigrationRecorder(wrapper).applied_migrations()) != expected:
            message = f"{target.name} does not check out after the restore; what it replaced is in {replaced}"
            raise ControlDbRestoreError(message)
        if differing := self._counts_differing(wrapper, loaded):
            message = (
                f"{target.name} does not hold the rows {backup.name} loads ({differing}); "
                f"what it replaced is in {replaced}"
            )
            raise ControlDbRestoreError(message)
        return replaced

    def _restore_over(self, backup: Path, target: PostgresTarget) -> dict[tuple[str, str], int]:
        directory = self._directory()
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".restore-") as scratch:
            script = Path(scratch) / "restore.sql"
            run_checked(
                [
                    "pg_restore",
                    "--clean",
                    "--if-exists",
                    "--no-owner",
                    "--no-privileges",
                    f"--file={script}",
                    str(backup),
                ],
                timeout=DUMP_TIMEOUT_SECONDS,
            )
            run_checked(
                [
                    "psql",
                    "--no-psqlrc",
                    "--quiet",
                    "--single-transaction",
                    "--set=ON_ERROR_STOP=1",
                    f"--command={_CLEAR_CONTROL_SCHEMA}",
                    f"--file={script}",
                    *target.arguments(),
                ],
                env=target.environment(),
                timeout=DUMP_TIMEOUT_SECONDS,
            )
            return script_row_counts(script)

    def _keep_replaced(self, database: BaseDatabaseWrapper, target: PostgresTarget) -> Path | None:
        if not database.introspection.table_names():
            return None
        name = f"replaced-{datetime.now(tz=UTC).strftime(f'{_TIMESTAMP_FORMAT}-%f')}.dump"
        try:
            return publish_checked_dump(target, self._directory() / name)
        except (CommandFailedError, OSError, RuntimeError) as failed:
            message = f"the control DB was not replaced: what it holds could not be kept first ({failed})"
            raise ControlDbRestoreError(message) from failed

    @staticmethod
    def _digest(migrations: list[tuple[str, str]]) -> str:
        return hashlib.sha256(repr(migrations).encode()).hexdigest()[:12]

    @staticmethod
    def _other_sessions(database: BaseDatabaseWrapper) -> int:
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
            return cursor.fetchall()[0][0]

    @staticmethod
    def _counts_differing(database: BaseDatabaseWrapper, loaded: Mapping[tuple[str, str], int]) -> str:
        differing = []
        with database.cursor() as cursor:
            for (schema, table), rows in sorted(loaded.items()):
                count = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema, table))
                cursor.execute(count.as_string(cursor.connection))
                if (found := cursor.fetchone()[0]) != rows:
                    differing.append(f"{schema}.{table}: {found} of {rows}")
        return ", ".join(differing)


def run_backup(
    *,
    retention_days: int = DB_BACKUP_RETENTION_DAYS,
    backup_dir: Path | None = None,
    source: PostgresTarget | None = None,
    now: datetime | None = None,
) -> BackupResult:
    """Take one backup and prune retention-expired artifacts — the engine entry point.

    Resolves the backup dir and source DB from live config when not injected
    (tests pass both). A source that names no database skips the dump but STILL runs
    the prune, so retention stays enforced regardless.
    """
    resolved_dir = backup_dir if backup_dir is not None else default_backup_dir()
    resolved_now = now if now is not None else datetime.now(tz=UTC)
    resolved_source = source if source is not None else PostgresTarget.of(connections[DEFAULT_DB_ALIAS].settings_dict)

    created: Path | None = None
    skipped_reason: str | None = None
    if not resolved_source.name:
        skipped_reason = "no control database is configured to dump"
        logger.info("db_backup: %s — pruning only", skipped_reason)
    else:
        created = create_backup(source=resolved_source, backup_dir=resolved_dir, now=resolved_now)
        logger.info("db_backup: wrote %s", created)

    pruned = prune_expired(backup_dir=resolved_dir, retention_days=retention_days, now=resolved_now)
    if pruned:
        logger.info("db_backup: pruned %d expired backup(s) past %d-day retention", len(pruned), retention_days)
    return BackupResult(created=created, pruned=pruned, skipped_reason=skipped_reason)


__all__ = [
    "BACKUP_DIR_NAMESPACE",
    "MAX_BACKUP_AGE_HOURS",
    "PRE_MIGRATION_COPIES_KEPT",
    "BackupArtifact",
    "BackupResult",
    "ControlDbRecovery",
    "ControlDbRestoreError",
    "PostgresTarget",
    "PreMigrationBackupError",
    "artifact_timestamp",
    "create_backup",
    "default_backup_dir",
    "dump_ledger",
    "existing_backups",
    "hours_since_last_backup",
    "newest_backup_at",
    "prune_expired",
    "publish_checked_dump",
    "run_backup",
]
