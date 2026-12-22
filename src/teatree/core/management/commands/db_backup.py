"""``manage.py db_backup`` — snapshot the control DB + prune keep-last-N-days retention.

The manual/CLI entry point onto the shared backup engine
(:mod:`teatree.utils.django_db.backup`) — the SAME engine the ``db_backup`` mini-loop's
mechanical handler drives, so a hand-run backup and the daily loop can never
diverge. ``--retention-days`` defaults to ``DB_BACKUP_RETENTION_DAYS``; pass it to
override for a one-off run. Anything touching the control DB lives in a management command (the project's
"anything touching the ORM/DB is a management command" rule).
"""

from typing import Annotated

import typer
from django.core.management import CommandError
from django_typer.management import TyperCommand

from teatree.utils.django_db.backup import DB_BACKUP_RETENTION_DAYS, run_backup
from teatree.utils.django_db.required_backup import required_snapshot


class Command(TyperCommand):
    help = "Back up teatree's control DB and prune past the keep-last-N-days retention."

    def handle(
        self,
        retention_days: Annotated[
            int,
            typer.Option(
                help="Days of backups to keep (default: the shipped retention). "
                "A non-positive value falls back to the shipped retention.",
            ),
        ] = 0,
    ) -> None:
        """Take one control-DB backup and prune expired copies. A run without a snapshot exits with an error."""
        effective = retention_days if retention_days > 0 else DB_BACKUP_RETENTION_DAYS
        result = run_backup(retention_days=effective)
        try:
            snapshot = required_snapshot(result)
        except RuntimeError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"backup written: {snapshot}")
        self.stdout.write(f"pruned {len(result.pruned)} backup(s) past the {effective}-day retention.")
