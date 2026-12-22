"""Control database measurements taken on the PostgreSQL server."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from django.db import DatabaseError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import CursorWrapper
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.utils.django_db.backup import BackupArtifact

_MAX_SAMPLE_AGE_SECONDS = 60
_UNAVAILABLE = "unavailable"
VOLUME_SAMPLE = "pg_stat_tmp/teatree-volume"


@dataclass(frozen=True, slots=True)
class ServerReading:
    version: str
    size_kib: int

    @property
    def summary(self) -> str:
        return f"PostgreSQL {self.version}, size {self.size_kib} KiB"


def read_server(cursor: CursorWrapper) -> ServerReading:
    cursor.execute("SELECT current_setting('server_version'), pg_database_size(current_database())")
    version, size = cursor.fetchall()[0]
    return ServerReading(version=version, size_kib=size // 1024)


def server_summary(cursor: CursorWrapper) -> str:
    return read_server(cursor).summary


def volume_free(sample: str | None, *, now: int) -> str:
    fields = re.fullmatch(r"([0-9]+) ([0-9]+)\n?", sample or "")
    if fields:
        recorded, free_kib = map(int, fields.groups())
        if 0 <= now - recorded <= _MAX_SAMPLE_AGE_SECONDS:
            return f"{free_kib // 1024} MiB"
    return _UNAVAILABLE


def _volume_reading(cursor: CursorWrapper) -> str:
    try:
        cursor.execute(
            "SELECT CASE WHEN has_function_privilege('pg_catalog.pg_read_file(text,bigint,bigint,boolean)', "
            "'EXECUTE') THEN pg_catalog.pg_read_file(%s, 0, 100, true) END, "
            "floor(extract(epoch FROM statement_timestamp()))::bigint",
            [VOLUME_SAMPLE],
        )
        sample, now = cursor.fetchall()[0]
    except DatabaseError:
        return _UNAVAILABLE
    return volume_free(sample, now=now)


@dataclass(frozen=True, slots=True)
class StorageMaintenance:
    volume: str = _UNAVAILABLE
    vacuum: str | None = None

    @property
    def summary(self) -> str:
        vacuum = f"last table vacuum {self.vacuum}" if self.vacuum is not None else "vacuum statistics unavailable"
        return f"server data volume free {self.volume}, {vacuum}"

    @property
    def available(self) -> bool:
        return self.volume != _UNAVAILABLE and self.vacuum is not None


def maintenance_summary(cursor: CursorWrapper) -> StorageMaintenance:
    volume = _volume_reading(cursor)
    try:
        cursor.execute("SELECT max(greatest(last_vacuum, last_autovacuum)) FROM pg_stat_user_tables")
        (latest,) = cursor.fetchall()[0]
    except DatabaseError:
        return StorageMaintenance(volume=volume)
    vacuum = latest.isoformat(timespec="seconds") if latest is not None else "unrecorded"
    return StorageMaintenance(volume=volume, vacuum=vacuum)


@dataclass(frozen=True, slots=True)
class ControlDatabaseHealth:
    """What the doctor and the Health page both show: the last good backup and the server's storage state."""

    now: datetime
    backup: "BackupArtifact | None" = None
    maintenance: StorageMaintenance = field(default_factory=StorageMaintenance)
    server: ServerReading | None = None
    backup_read_failure: str = ""

    @property
    def storage_line(self) -> str:
        size = f"{self.server.size_kib} KiB" if self.server is not None else _UNAVAILABLE
        return f"database size {size}, {self.maintenance.summary}"

    @property
    def backup_hours(self) -> float | None:
        return self.backup.age_hours(self.now) if self.backup is not None else None

    @property
    def backup_needs_attention(self) -> bool:
        return self.backup is None or self.backup.stale(self.now)

    @property
    def backup_state(self) -> str:
        if self.backup_read_failure:
            return f"the backup directory cannot be read ({self.backup_read_failure})"
        return "no backup exists" if self.backup is None else f"the newest backup is {self.backup_hours:.0f} h old"


def read_control_database_health(
    connection: BaseDatabaseWrapper, *, server: ServerReading | None = None
) -> ControlDatabaseHealth:
    """Read the backup and the storage state once; *server* is a reading the caller already took."""
    from teatree.utils.django_db.backup import BackupArtifact, default_backup_dir

    now = timezone.now()
    backup, backup_read_failure = None, ""
    try:
        backup = BackupArtifact.latest(default_backup_dir(), now=now)
    except OSError as exc:
        backup_read_failure = str(exc)
    try:
        with connection.cursor() as cursor:
            server = server or read_server(cursor)
            maintenance = maintenance_summary(cursor)
    except DatabaseError:
        maintenance = StorageMaintenance()
    return ControlDatabaseHealth(
        now=now, backup=backup, maintenance=maintenance, server=server, backup_read_failure=backup_read_failure
    )
