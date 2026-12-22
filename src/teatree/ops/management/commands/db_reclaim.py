"""``manage.py db_reclaim`` — the database rung of the disk reclaim ladder: list what it would drop, or drop it."""

from datetime import timedelta
from typing import Annotated

import typer
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.cleanup.reclaim_pressure import (
    ARTIFACT_IDLE_DAYS,
    DISK_CRIT_FREE_GB,
    DISK_WARN_FREE_GB,
    effective_idle_days,
)
from teatree.ticket_database.database_reclaim import (
    drop_all,
    list_databases,
    owners_by_database,
    plan,
    report,
    shared_connection,
    ticket_states,
)

FreeGib = Annotated[
    float | None,
    typer.Option("--free-gib", min=0, help="The free room on the data disk; the idle window shrinks as it does."),
]


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """The database rung of the disk reclaim ladder: list | apply."""

    @command(name="list")
    def list_candidates(self, free_gib: FreeGib = None) -> None:
        """List every database with whether the rung would drop it and why; drops nothing."""
        self._run(free_gib, apply=False)

    @command()
    def apply(self, free_gib: FreeGib = None) -> None:
        """Drop the databases the list shows as dropped."""
        self._run(free_gib, apply=True)

    def _run(self, free_gib: float | None, *, apply: bool) -> None:
        try:
            connection = shared_connection()
        except RuntimeError as refusal:
            self.stderr.write(f"  refused: the db login cannot be read ({refusal}); nothing was dropped")
            raise SystemExit(1) from refusal
        databases = list_databases(connection)
        if databases is None:
            self.stderr.write("  refused: the db service cannot be listed; nothing was dropped")
            raise SystemExit(1)
        idle_days = effective_idle_days(
            free_gb=free_gib, warn_gb=DISK_WARN_FREE_GB, crit_gb=DISK_CRIT_FREE_GB, idle_days=ARTIFACT_IDLE_DAYS
        )
        now = timezone.now()
        owners = owners_by_database(now, timedelta(days=idle_days or 0))
        decisions = plan(databases, owners, now=now.timestamp(), idle_days=idle_days, tickets=ticket_states())
        window = "no wait (the disk is short)" if idle_days is None else f"{idle_days:.1f} days"
        self.stdout.write(f"  idle window for a database no worktree names: {window}")
        for line in report(decisions, applied=apply):
            self.stdout.write(f"  {line}")
        if not apply:
            return
        for line in drop_all(decisions, connection):
            self.stdout.write(f"  {line}")
        after = list_databases(connection)
        if after is not None:
            self.stdout.write(
                f"  after: {len(after)} databases, {sum(database.size for database in after) // 2**20} MB"
            )
