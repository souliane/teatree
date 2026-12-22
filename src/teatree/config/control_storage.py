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
    size_bytes: int

    @property
    def summary(self) -> str:
        return f"PostgreSQL {self.version}, size {self.size_bytes // 1024} KiB"


def read_server(cursor: CursorWrapper) -> ServerReading:
    cursor.execute("SELECT current_setting('server_version'), pg_database_size(current_database())")
    version, size = cursor.fetchall()[0]
    return ServerReading(version=version, size_bytes=size)


def server_summary(cursor: CursorWrapper) -> str:
    return read_server(cursor).summary


def volume_free(sample: str | None, *, now: int) -> int | None:
    fields = re.fullmatch(r"([0-9]+) ([0-9]+)\n?", sample or "")
    if fields:
        recorded, free_kib = map(int, fields.groups())
        if 0 <= now - recorded <= _MAX_SAMPLE_AGE_SECONDS:
            return free_kib * 1024
    return None


def _read_volume_free(cursor: CursorWrapper) -> int | None:
    cursor.execute(
        "SELECT CASE WHEN has_function_privilege('pg_catalog.pg_read_file(text,bigint,bigint,boolean)', "
        "'EXECUTE') THEN pg_catalog.pg_read_file(%s, 0, 100, true) END, "
        "floor(extract(epoch FROM statement_timestamp()))::bigint",
        [VOLUME_SAMPLE],
    )
    sample, now = cursor.fetchall()[0]
    return volume_free(sample, now=now)


@dataclass(frozen=True, slots=True)
class StorageMaintenance:
    volume_readable: bool = False
    volume_free_bytes: int | None = None
    vacuum_readable: bool = False
    last_vacuum: datetime | None = None

    @property
    def summary(self) -> str:
        volume = _UNAVAILABLE if self.volume_free_bytes is None else f"{self.volume_free_bytes // 1024**2} MiB"
        recorded = self.last_vacuum.isoformat(timespec="seconds") if self.last_vacuum is not None else "unrecorded"
        vacuum = f"last table vacuum {recorded}" if self.vacuum_readable else "vacuum statistics unavailable"
        return f"server data volume free {volume}, {vacuum}"

    @property
    def available(self) -> bool:
        return self.volume_free_bytes is not None and self.vacuum_readable

    @property
    def read_failed(self) -> bool:
        return not (self.volume_readable and self.vacuum_readable)


def maintenance_summary(cursor: CursorWrapper) -> StorageMaintenance:
    volume_readable, volume_free_bytes = True, None
    try:
        volume_free_bytes = _read_volume_free(cursor)
    except DatabaseError:
        volume_readable = False
    try:
        cursor.execute("SELECT max(greatest(last_vacuum, last_autovacuum)) FROM pg_stat_user_tables")
        (last_vacuum,) = cursor.fetchall()[0]
    except DatabaseError:
        return StorageMaintenance(volume_readable=volume_readable, volume_free_bytes=volume_free_bytes)
    return StorageMaintenance(
        volume_readable=volume_readable,
        volume_free_bytes=volume_free_bytes,
        vacuum_readable=True,
        last_vacuum=last_vacuum,
    )


@dataclass(frozen=True, slots=True)
class ControlDatabaseHealth:
    """What the doctor and the Health page both show: the last good backup and the server's storage state."""

    now: datetime
    backup: "BackupArtifact | None" = None
    maintenance: StorageMaintenance = field(default_factory=StorageMaintenance)
    server: ServerReading | None = None
    backup_read_failure: str = ""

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
