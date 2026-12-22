"""Tests for ``teatree.utils.thread_db`` — per-thread Django DB connection hygiene."""

import threading

import psycopg2.extensions
from django.db import connection, connections
from django.test import TestCase

from teatree.utils.thread_db import close_thread_db_connections


def _open_connection_and_close_thread_connections() -> psycopg2.extensions.connection:
    """Open this thread's Django connection, then run the helper; return the raw handle."""
    connection.ensure_connection()
    raw = connection.connection
    close_thread_db_connections()
    return raw


def _run_on_worker_thread(target: "object") -> object:
    """Run *target* on a throwaway worker thread and return its result."""
    captured: list[object] = []
    thread = threading.Thread(target=lambda: captured.append(target()))  # ty: ignore[call-non-callable]
    thread.start()
    thread.join()
    return captured[0]


def _is_closed(raw: psycopg2.extensions.connection) -> bool:
    return bool(raw.closed)


class TestCloseThreadDbConnections(TestCase):
    """The helper releases a worker thread's raw handle, and never the main thread's."""

    def test_closes_a_worker_threads_raw_db_handle(self) -> None:
        raw = _run_on_worker_thread(_open_connection_and_close_thread_connections)

        assert isinstance(raw, psycopg2.extensions.connection)
        assert _is_closed(raw), "the worker thread's raw DB handle was left open"

    def test_dereferences_the_wrapper_so_django_reopens(self) -> None:
        def _wrapper_after_close() -> object:
            connection.ensure_connection()
            close_thread_db_connections()
            return connection.connection

        assert _run_on_worker_thread(_wrapper_after_close) is None

    def test_refuses_to_close_the_main_threads_connection(self) -> None:
        """The main thread owns the TestCase's transaction — closing it would break the suite."""
        connection.ensure_connection()
        raw = connection.connection

        close_thread_db_connections()

        assert not _is_closed(raw), "the main thread's connection must survive"
        assert connection.connection is raw

    def test_is_a_no_op_for_a_thread_that_never_opened_a_connection(self) -> None:
        def _never_touches_the_orm() -> object:
            close_thread_db_connections()
            return [c.connection for c in connections.all(initialized_only=True)]

        assert _run_on_worker_thread(_never_touches_the_orm) in ([], [None])
