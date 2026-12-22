"""Django-free read-only access to the control database: one PostgreSQL session per read.

The URL comes from its one home (:func:`teatree.config.control_database.control_db_url`). With no URL
there is no control database in this process, so every cold read answers the caller's default, as an
absent database always did. With a URL set, a read that cannot run (an invalid URL, a refused
connection, a statement over the timeout, a missing table) is reported as unreadable, never mistaken
for an empty answer; confirmed probes also report whether the query ran.
"""

import os
from collections.abc import Callable, Mapping
from contextlib import closing
from typing import TYPE_CHECKING, cast

from teatree.config.control_database import ControlDatabaseUrlError, connection_keywords, control_db_url

if TYPE_CHECKING:
    import psycopg2.extensions

CONNECT_TIMEOUT_SECONDS = 3
STATEMENT_TIMEOUT_MS = 2000


class ColdReadError(RuntimeError):
    """The control database could not be read: an invalid URL, no connection, or a failed query."""


def read_readonly[T](url: str, read: "Callable[[psycopg2.extensions.cursor], T]") -> T:
    """Run *read* on a read-only session to *url*; every failure to do so is a :class:`ColdReadError`."""
    try:
        import psycopg2
    except ImportError as exc:
        message = f"the PostgreSQL driver is not importable ({exc})"
        raise ColdReadError(message) from exc
    try:
        keywords = connection_keywords(
            url,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            session_options=f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT_MS}",
        )
    except ControlDatabaseUrlError as exc:
        raise ColdReadError(str(exc)) from None
    try:
        with closing(psycopg2.connect(**keywords)) as connection:
            connection.set_session(readonly=True, autocommit=True)
            with connection.cursor() as cursor:
                return read(cursor)
    except psycopg2.Error as exc:
        raise ColdReadError(str(exc).strip() or exc.__class__.__name__) from exc


_QUERY_ERROR: object = object()


def _execute_readonly(url: str, query: str, parameters_bindings: tuple[object, ...], *, many: bool = False) -> object:
    """The fetched row (all rows when *many*), ``None`` for no row, or ``_QUERY_ERROR`` when the read failed."""

    def fetch(cursor: "psycopg2.extensions.cursor") -> object:
        cursor.execute(query, parameters_bindings)
        return cursor.fetchall() if many else cursor.fetchone()

    try:
        return read_readonly(url, fetch)
    except ColdReadError:
        return _QUERY_ERROR


def fetch_one(url: str, query: str, parameters_bindings: tuple[object, ...]) -> tuple[object, ...] | None:
    """Read-only single-row `query`; fails open to `None` on any error or a missing row."""
    return fetch_one_confirmed(url, query, parameters_bindings)[0]


def fetch_one_confirmed(
    url: str, query: str, parameters_bindings: tuple[object, ...]
) -> tuple[tuple[object, ...] | None, bool]:
    """`(row, ran)`: the row, plus whether the read actually RAN.

    A security gate must tell a clean "no such row" from a store it could not read at all;
    `fetch_one` collapses both to `None`, which only a fail-open caller may do.
    """
    row = _execute_readonly(url, query, parameters_bindings)
    if row is _QUERY_ERROR:
        return (None, False)
    return (cast("tuple[object, ...] | None", row), True)


def row_exists(
    query: str,
    parameters_bindings: tuple[object, ...] = (),
    *,
    on_error: bool,
    env: Mapping[str, str] = os.environ,
    db_url: str | None = None,
) -> bool:
    """Whether `query` (a `SELECT … LIMIT 1` existence probe) returns any row.

    A database that runs the query answers `True` iff a row matched. Anything that leaves the
    answer UNCONFIRMED (no URL, an invalid URL, a refused connection, an absent table) resolves
    to `on_error`: a hot-path caller passes `on_error=True` to FAIL OPEN, so a pending row is never
    silently dropped and the caller falls back to Django and the real ORM query.
    """
    url = db_url if db_url is not None else control_db_url(env)
    if not url:
        return on_error
    row = _execute_readonly(url, query, parameters_bindings)
    if row is _QUERY_ERROR:
        return on_error
    return row is not None
