"""Bounded retry on a transient PostgreSQL lock failure for the control-DB writes.

:func:`is_transient_lock_error` is the one classifier of a ``DatabaseError`` the control database may
raise only because another session held a lock: a deadlock victim (``40P01``), a ``lock_timeout``
expiry (``55P03``) or a serialization failure (``40001``). :func:`is_missing_table_error` is its
sibling for a pre-migration missing relation, and :func:`is_connection_failure` for a server that cannot be
reached. Anything else is a real failure that must surface.

:func:`skip_when_locked` scopes an advisory write (a health row) that a lock may drop
without failing its caller.

:func:`retry_on_locked` wraps a whole DB-write callable in a small bounded retry with
exponential backoff. It retries only outside an open transaction: PostgreSQL aborts the
transaction on the error, so the retry must re-enter ``atomic()`` itself, and a callable that
is already inside one re-raises. The wrapped callable must be idempotent on retry: the merge
post hook re-reads the CLEAR ``select_for_update``-locked and re-asserts the
single-use guard, so re-running it consumes the CLEAR exactly once.

:func:`wait_out_locked_writes` is the connection-level twin for a finished run that must
not be lost to a lock: a scope (or decorator) re-issuing one cursor statement at a time
outside a transaction. Use it where the code is not idempotent as a whole; use
:func:`retry_on_locked` where the callable owns its transaction.
"""

import logging
import re
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from typing import TYPE_CHECKING, cast

from django.db import DEFAULT_DB_ALIAS, DatabaseError, OperationalError, ProgrammingError, connections

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper

logger = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 5
DEFAULT_BASE_DELAY = 0.05

_FIRST_DELAY = 0.5
_MAX_DELAY = 8.0
_WAIT_BUDGET = 60.0

TRANSIENT_LOCK_SQLSTATES = frozenset({"40P01", "55P03", "40001"})
SERVER_UNAVAILABLE_SQLSTATES = frozenset({"57P01", "57P02", "57P03"})
CONNECTION_SQLSTATE_CLASS = "08"
_MISSING_TABLE_MARKERS = ("does not exist", "undefined table")
_DBAPI_ERROR_TUPLE = re.compile(r'\(\d+,\s*"(.*)"\)')


def _missing_table_pattern(table: str) -> re.Pattern[str]:
    name = rf"(?:[\w$]+\.)?{re.escape(table.casefold())}"
    quoted = rf"""(?:{name}|"{name}"|'{name}'|`{name}`)"""
    return re.compile(f"relation {quoted} does not exist")


def is_transient_lock_error(exc: DatabaseError) -> bool:
    """True iff *exc* is PostgreSQL reporting a deadlock, a lock timeout or a serialization failure."""
    return getattr(exc.__cause__, "pgcode", None) in TRANSIENT_LOCK_SQLSTATES


def is_connection_failure(exc: DatabaseError) -> bool:
    """True iff *exc* is the server being unreachable or dropping the connection: refused, reset or restarting."""
    from teatree.db.postgres.base import ControlDatabaseUnsetError

    pgcode = getattr(exc.__cause__, "pgcode", None)
    return (
        isinstance(exc, OperationalError)
        and not isinstance(exc, ControlDatabaseUnsetError)
        and (pgcode is None or pgcode in SERVER_UNAVAILABLE_SQLSTATES or pgcode.startswith(CONNECTION_SQLSTATE_CLASS))
    )


def is_missing_table_error(exc: DatabaseError, *, table: str = "") -> bool:
    """True iff *exc* is a pre-migration missing relation, not a live-DB failure.

    A ``ProgrammingError`` is the schema class by construction; an
    ``OperationalError`` is the same class only when it names the missing
    relation, so a refused connection stays distinguishable from an unmigrated database.
    With *table*, only an error naming
    exactly that table counts (optionally qualified by its schema, and unwrapped from a
    DB-API ``(code, "message")`` tuple): an unrelated table or a missing column stays a failure.
    """
    if table:
        message = str(exc).partition("\n")[0].strip().casefold()
        wrapped = _DBAPI_ERROR_TUPLE.fullmatch(message)
        return _missing_table_pattern(table).fullmatch(wrapped[1] if wrapped else message) is not None
    if isinstance(exc, ProgrammingError):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _MISSING_TABLE_MARKERS)


@contextmanager
def skip_when_locked(write: str) -> Generator[None]:
    """Run an advisory write that may be dropped on a transient lock; every other error surfaces."""
    try:
        yield
    except OperationalError as exc:
        if not is_transient_lock_error(exc):
            raise
        logger.warning("%s skipped: %s", write, exc)


def retry_on_locked[T](
    operation: Callable[[], T],
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
) -> T:
    """Run *operation*, retrying only on a transient lock failure, and only outside a transaction.

    Exponential backoff (``base_delay``, doubling each retry) up to *attempts*
    total tries. A non-transient ``OperationalError`` or any other exception
    propagates immediately, as does any error raised inside an open transaction (the
    server aborted it); a still-locked DB after the final attempt re-raises
    the last lock error so a genuinely stuck lock surfaces a clear failure.
    """
    for attempt in range(attempts - 1):
        try:
            return operation()
        except OperationalError as exc:
            if not is_transient_lock_error(exc) or connections[DEFAULT_DB_ALIAS].in_atomic_block:
                raise
            delay = base_delay * (2**attempt)
            logger.info(
                "db_retry: transient lock failure on attempt %d/%d — backing off %.3fs",
                attempt + 1,
                attempts,
                delay,
            )
            time.sleep(delay)
    return operation()


class _WaitOutLockedStatements:
    """Django ``execute_wrapper`` re-issuing one statement that lost a lock to another session."""

    def __init__(self, connection: "BaseDatabaseWrapper") -> None:
        self.connection = connection

    def __call__(self, execute: Callable[..., object], sql: str, params: object, *forwarded: object) -> object:
        many, _context = forwarded
        give_up_at = time.monotonic() + _WAIT_BUDGET
        delay = _FIRST_DELAY
        while True:
            try:
                return execute(sql, params, *forwarded)
            except OperationalError as exc:
                transaction_open = self.connection.in_atomic_block or not self.connection.get_autocommit()
                if many or transaction_open or not is_transient_lock_error(exc) or time.monotonic() >= give_up_at:
                    raise
                logger.info("db_retry: statement lost a lock — re-issuing in %.1fs", delay)
                time.sleep(delay)
                delay = min(delay * 2, _MAX_DELAY)


@contextmanager
def wait_out_locked_writes(using: str = "default") -> Generator[None]:
    """Re-issue any statement of *using* that fails on a transient lock, within a bounded wait.

    A statement is re-issued only outside a transaction and never as ``executemany``; any other
    error surfaces at once. Reentrant: an inner scope adds nothing, so the budget never doubles.
    """
    connection = connections[using]
    if any(isinstance(wrapper, _WaitOutLockedStatements) for wrapper in connection.execute_wrappers):
        yield
    else:
        # Django's ``execute_wrapper`` is an unannotated ``@contextmanager``.
        scope = cast("AbstractContextManager[None]", connection.execute_wrapper(_WaitOutLockedStatements(connection)))
        with scope:
            yield
