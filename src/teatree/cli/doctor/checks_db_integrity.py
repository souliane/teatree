"""The control-database probe for `t3 doctor check`: PostgreSQL answers, is migrated and is backed up."""

import typer
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor

from teatree.config.control_storage import ControlDatabaseHealth, read_control_database_health, read_server
from teatree.utils.django_db.backup import MAX_BACKUP_AGE_HOURS


def _check_database_health() -> bool:
    """FAIL on an unreachable or unmigrated control database; WARN on a stale backup."""
    try:
        with connection.cursor() as cursor:
            server = read_server(cursor)
        executor = MigrationExecutor(connection)
        pending = executor.migration_plan(executor.loader.graph.leaf_nodes())
        applied = len(executor.loader.applied_migrations)
    except (ImproperlyConfigured, DatabaseError) as exc:
        typer.secho(f"FAIL  Control DB: cannot reach PostgreSQL ({exc.__class__.__name__}: {exc})", fg=typer.colors.RED)
        return False
    if not applied:
        typer.secho(
            "FAIL  Control DB schema: no migration is applied — the database has never been set up. "
            "Run migrations, or restore the newest .dump under the teatree backups directory.",
            fg=typer.colors.RED,
        )
        return False
    if pending:
        typer.secho(
            f"FAIL  Control DB schema: {len(pending)} migration(s) pending "
            f"({pending[0][0].app_label}.{pending[0][0].name} first); run migrations before serving this release.",
            fg=typer.colors.RED,
        )
        return False
    typer.secho(f"OK    Control DB: {server.summary}, {applied} migration(s) applied", fg=typer.colors.GREEN)
    health = read_control_database_health(connection, server=server)
    typer.secho(health.maintenance.summary, fg=None if health.maintenance.available else typer.colors.YELLOW)
    return _backup_is_recent(health) and health.maintenance.available


def _backup_is_recent(health: ControlDatabaseHealth) -> bool:
    backup = health.backup
    if backup is None or health.backup_needs_attention:
        typer.secho(
            f"WARN  Control DB backup: {health.backup_state}; "
            f"the daily db_backup loop should keep one under {MAX_BACKUP_AGE_HOURS} h.",
            fg=typer.colors.YELLOW,
        )
        return False
    typer.secho(f"OK    Control DB backup: newest is {health.backup_hours:.0f} h old", fg=typer.colors.GREEN)
    return True
