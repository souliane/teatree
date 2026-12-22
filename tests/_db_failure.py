"""A ``DatabaseError`` shaped like Django's over a psycopg2 error: the SQLSTATE rides ``__cause__.pgcode``."""

from django.db import DatabaseError, OperationalError

LOCK_TIMEOUT = "55P03"
DEADLOCK = "40P01"
SERIALIZATION_FAILURE = "40001"
SERVER_SHUTTING_DOWN = "57P01"
CONNECTION_EXCEPTION = "08006"
UNDEFINED_TABLE = "42P01"
LOCK_TIMEOUT_MESSAGE = "canceling statement due to lock timeout"


class SqlStateError(Exception):
    def __init__(self, pgcode: str | None) -> None:
        super().__init__(pgcode)
        self.pgcode = pgcode


def database_failure(
    pgcode: str | None = LOCK_TIMEOUT,
    message: str = LOCK_TIMEOUT_MESSAGE,
    *,
    kind: type[DatabaseError] = OperationalError,
) -> DatabaseError:
    failure = kind(message)
    failure.__cause__ = SqlStateError(pgcode)
    return failure
