"""The ways a control database can be out of reach or busy, for the fail-open tests of the cold readers and writer."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

import psycopg2
from psycopg2 import sql

from tests._control_store import ControlStore

UNREACHABLE_CONTROL_DB_URL = "postgresql://nobody:unused@127.0.0.1:1/control"
ABSENT_DATABASE = "no_such_control_database"
DATABASE_WITHOUT_THE_TABLES = "postgres"


def url_of_database(store: ControlStore, name: str) -> str:
    return urlunsplit(urlsplit(store.url)._replace(path=f"/{name}"))


def url_of_an_unreachable_server(_store: ControlStore) -> str:
    return UNREACHABLE_CONTROL_DB_URL


def url_of_a_database_without_the_tables(store: ControlStore) -> str:
    return url_of_database(store, DATABASE_WITHOUT_THE_TABLES)


def url_of_an_absent_database(store: ControlStore) -> str:
    return url_of_database(store, ABSENT_DATABASE)


@contextmanager
def table_locked_exclusively(
    store: ControlStore, table: str = "teatree_config_setting", *, release_after: float | None = None
) -> Iterator[None]:
    """Another session holds *table* exclusively: every read waits until the block ends or *release_after* passes."""
    holder = psycopg2.connect(store.url)
    release = threading.Timer(release_after, holder.rollback) if release_after is not None else None
    try:
        with holder.cursor() as cursor:
            cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.Identifier(table)))
        if release is not None:
            release.start()
        yield
    finally:
        if release is not None:
            release.cancel()
        holder.rollback()
        holder.close()
