"""A case that runs the loops' scan pool keeps what its scanners write inside its own transaction."""

from collections.abc import Callable
from concurrent.futures import Future
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from psycopg2 import sql


class InlineScanPool:
    """The loops' scan pool on the test's own thread, so what a scanner writes stays inside the test's transaction."""

    def __init__(self, *, max_workers: int) -> None:
        del max_workers

    @staticmethod
    def submit(fn: Callable[[object], object], job: object) -> Future:
        future: Future = Future()
        future.set_running_or_notify_cancel()
        future.set_result(fn(job))
        return future

    def shutdown(self) -> None:
        return None


def committed_rows() -> dict[str, int]:
    """Each table's rows as a second connection sees them: only what was committed, never the case's own writes."""
    other = connection.copy()
    try:
        tables = [name for name in other.introspection.table_names() if name.startswith("teatree_")]
        with other.cursor() as cursor:
            counted = sql.SQL("SELECT {}, count(*) FROM {}")
            union = sql.SQL(" UNION ALL ").join(
                counted.format(sql.Literal(name), sql.Identifier(name)) for name in tables
            )
            cursor.execute(union)
            return dict(cursor.fetchall())
    finally:
        other.close()


def nothing_committed_since(before: dict[str, int]) -> None:
    grown = {
        table: count - before.get(table, 0) for table, count in committed_rows().items() if count > before.get(table, 0)
    }
    if grown:
        msg = f"rows committed outside the case outlive it in the reused test database: {grown}"
        raise AssertionError(msg)


def scans_inside_the_case(case: TestCase) -> None:
    case.addCleanup(nothing_committed_since, committed_rows())
    case.enterContext(patch("teatree.loop.phases.scan._AbandonableScanPool", InlineScanPool))
