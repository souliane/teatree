from collections.abc import Callable, Generator
from contextlib import contextmanager

from django.db import DatabaseError, connection

from teatree.core.models import WorkerGeneration


@contextmanager
def missing_generation_registry() -> Generator[None]:
    table = WorkerGeneration._meta.db_table
    hidden = f"{table}_held_for_test"
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f"ALTER TABLE {quote(table)} RENAME TO {quote(hidden)}")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER TABLE {quote(hidden)} RENAME TO {quote(table)}")


@contextmanager
def generation_database_error(error: DatabaseError) -> Generator[None]:
    table = WorkerGeneration._meta.db_table

    def fail_registry_query(execute: Callable[..., object], sql: str, *rest: object) -> object:
        if table in sql:
            raise error
        return execute(sql, *rest)

    with connection.execute_wrapper(fail_registry_query):
        yield
