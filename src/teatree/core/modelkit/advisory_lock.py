import threading
from collections.abc import Generator
from contextlib import contextmanager

from django.db import DEFAULT_DB_ALIAS, connections
from django.db.transaction import TransactionManagementError


def advisory_transaction_lock(name: str, *, using: str = DEFAULT_DB_ALIAS) -> None:
    """Hold the lock called *name* until the enclosing transaction ends; callers using one name run one after another.

    For a read-then-write that must exclude a rival when no row exists yet to ``select_for_update`` (the
    first row of a single-row table, a registry document that may be absent).
    """
    _transaction_lock(name, using, wait=True)


def try_advisory_transaction_lock(name: str, *, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Refuse contention instead of waiting while an outer transaction holds other locks."""
    return _transaction_lock(name, using, wait=False)


def _transaction_lock(name: str, using: str, *, wait: bool) -> bool:
    connection = connections[using]
    if not connection.in_atomic_block:
        message = f"the advisory lock {name!r} lasts as long as a transaction, and none is open"
        raise TransactionManagementError(message)
    with connection.cursor() as cursor:
        if not wait:
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", [name])
            return bool(cursor.fetchone()[0])
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [name])
        return True


class _HeldClaims(threading.local):
    def __init__(self) -> None:
        self.names: set[str] = set()


_held = _HeldClaims()


def advisory_session_held(name: str) -> bool:
    """Observe a claim without ever taking it away from a worker racing the read."""
    # PostgreSQL splits a single bigint key (objsubid 1) across classid and objid.
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM pg_locks
            WHERE locktype = 'advisory' AND granted AND objsubid = 1
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND (classid::bigint << 32 | objid::bigint) = hashtextextended(%s, 0)
            """,
            [name],
        )
        return cursor.fetchone() is not None


@contextmanager
def advisory_session_claim(name: str) -> Generator[bool]:
    # Postgres grants a session lock again to the session holding it, so a nested claim is refused here.
    if name in _held.names:
        yield False
        return
    _held.names.add(name)
    try:
        with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", [name])
            result = cursor.fetchone()
            claimed = bool(result and result[0])
            try:
                yield claimed
            finally:
                if claimed:
                    cursor.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", [name])
    finally:
        _held.names.discard(name)
