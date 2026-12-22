"""``manage.py db_restore`` — put a control-DB backup back in place.

The one command that undoes a migration from the copy taken before it. It runs against the database with no other
session connected; the engine is :mod:`teatree.utils.django_db.backup`.
"""

from pathlib import Path
from typing import Annotated, ClassVar

import typer
from django.core.management import CommandError
from django.db import connections
from django_typer.management import TyperCommand

from teatree.utils.django_db.backup import ControlDbRecovery, ControlDbRestoreError, default_backup_dir


class Command(TyperCommand):
    help = (
        "Replace the control DB with a backup and keep a dump of what it replaced. "
        "Stop every process that uses it first."
    )
    requires_system_checks: ClassVar[list[str]] = []

    def handle(
        self,
        backup: Annotated[str, typer.Argument(help="A backup file: its path, or its name in the backup directory.")],
        *,
        yes: Annotated[bool, typer.Option("--yes", help="Confirm that the control DB is to be replaced.")] = False,
    ) -> None:
        """Check the backup, refuse while the database is open, then replace it."""
        source = Path(backup) if Path(backup).is_file() else default_backup_dir() / backup
        if not yes:
            message = f"db_restore replaces the control DB with {source}; pass --yes to confirm"
            raise CommandError(message)
        connections.close_all()
        try:
            replaced = ControlDbRecovery().restore(source)
        except ControlDbRestoreError as refused:
            raise CommandError(str(refused)) from refused
        kept = f"kept in {replaced}" if replaced is not None else "nothing, the database was empty"
        self.stdout.write(f"restored {source}; what it replaced: {kept}")
