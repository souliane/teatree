"""The server-side readings the control-database maintenance takes from PostgreSQL, answered with fixed values."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime

from django.db.backends.base.base import BaseDatabaseWrapper

_FRESH_SAMPLE = (
    "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint || %s, "
    "floor(extract(epoch FROM statement_timestamp()))::bigint"
)


@contextmanager
def _answered(connection: BaseDatabaseWrapper, *, marker: str, sql: str, params: list[object]) -> Iterator[None]:
    def answer(execute: Callable[..., object], asked: str, asked_params: object, *context: object) -> object:
        if marker in asked:
            return execute(sql, params, *context)
        return execute(asked, asked_params, *context)

    with connection.execute_wrapper(answer):
        yield


def volume_sample(connection: BaseDatabaseWrapper, *, free_kib: int) -> AbstractContextManager[None]:
    return _answered(connection, marker="pg_read_file", sql=_FRESH_SAMPLE, params=[f" {free_kib}"])


def database_size(connection: BaseDatabaseWrapper, *, kib: int) -> AbstractContextManager[None]:
    return _answered(
        connection, marker="pg_database_size", sql="SELECT %s::text, %s::bigint", params=["17.0", kib * 1024]
    )


def no_volume_sample(connection: BaseDatabaseWrapper) -> AbstractContextManager[None]:
    return _answered(
        connection,
        marker="pg_read_file",
        sql="SELECT NULL::text, floor(extract(epoch FROM statement_timestamp()))::bigint",
        params=[],
    )


def last_vacuum(connection: BaseDatabaseWrapper, *, at: datetime | None) -> AbstractContextManager[None]:
    return _answered(connection, marker="FROM pg_stat_user_tables", sql="SELECT %s::timestamptz", params=[at])
