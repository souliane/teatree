"""A test database's migration ledger as a session of its own sees it: Django's rows, and every schema holding one.

A second session sees what a test committed and nothing it left uncommitted. A ledger table in a second schema counts:
``pg_restore --table`` matches it too, so a dump of the database no longer reads back as the ledger Django keeps.
"""

from contextlib import closing
from dataclasses import dataclass

import psycopg2
from django.db.migrations.recorder import MigrationRecorder
from psycopg2 import sql

_SHOWN_ROWS = 3


def _some(rows: list[tuple[str, str]]) -> str:
    shown = ", ".join(f"{app}.{name}" for app, name in rows[:_SHOWN_ROWS])
    return f"{shown}, ..." if len(rows) > _SHOWN_ROWS else shown


@dataclass(frozen=True, slots=True)
class LedgerReading:
    rows: frozenset[tuple[str, str]]
    schemas: tuple[str, ...]

    @property
    def has_a_second_ledger(self) -> bool:
        return len(self.schemas) > 1

    def changes_since(self, before: "LedgerReading") -> list[str]:
        changes = []
        if gone := sorted(before.rows - self.rows):
            changes.append(f"{len(gone)} applied migration rows gone ({_some(gone)})")
        if added := sorted(self.rows - before.rows):
            changes.append(f"{len(added)} applied migration rows added ({_some(added)})")
        if self.schemas != before.schemas:
            changes.append(f"ledger tables in schemas {list(self.schemas)}, migrated with {list(before.schemas)}")
        return changes


def read_ledger(connect: dict[str, object]) -> LedgerReading:
    """The ledger of the database *connect* names, ``psycopg2.connect`` keywords as Django builds them."""
    table = MigrationRecorder.Migration._meta.db_table
    with closing(psycopg2.connect(**connect)) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT schemaname FROM pg_tables WHERE tablename = %s ORDER BY schemaname", [table])
        schemas = tuple(schema for (schema,) in cursor.fetchall())
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [table])
        if not cursor.fetchone()[0]:
            return LedgerReading(frozenset(), schemas)
        cursor.execute(sql.SQL("SELECT app, name FROM {}").format(sql.Identifier(table)))
        return LedgerReading(frozenset(cursor.fetchall()), schemas)
