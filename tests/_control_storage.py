"""The server-side volume sample the control-database maintenance reading takes from PostgreSQL."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from django.db.backends.base.base import BaseDatabaseWrapper

_FRESH_SAMPLE = (
    "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint || %s, "
    "floor(extract(epoch FROM statement_timestamp()))::bigint"
)


@contextmanager
def volume_sample(connection: BaseDatabaseWrapper, *, free_kib: int) -> Iterator[None]:
    def answer(execute: Callable[..., object], sql: str, params: object, *context: object) -> object:
        if "pg_read_file" in sql:
            return execute(_FRESH_SAMPLE, [f" {free_kib}"], *context)
        return execute(sql, params, *context)

    with connection.execute_wrapper(answer):
        yield
