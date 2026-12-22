"""A migrated private PostgreSQL database a child process opens by URL, dropped when the block ends."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connections

from tests._database_url import database_url_of
from tests.db_alias import private_databases


@contextmanager
def private_database_url() -> Iterator[str]:
    with private_databases() as new_alias:
        yield database_url_of(connections.databases[new_alias()])
