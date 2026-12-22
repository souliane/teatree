"""Hold a row lock from a second session, the contention the retry and write-window tests need.

Only a transactional test can use it: the row must be committed for a second session to lock it.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg2
import psycopg2.errors
import pytest
from django.db import connection
from psycopg2 import sql

HOLD_SECONDS = 1.0


def _second_session() -> psycopg2.extensions.connection:
    settings = connection.settings_dict
    return psycopg2.connect(
        dbname=str(settings["NAME"]),
        user=str(settings["USER"]),
        password=str(settings["PASSWORD"]),
        host=str(settings["HOST"]),
        port=str(settings["PORT"]),
    )


def _lock_row(table: str) -> sql.Composable:
    return sql.SQL("SELECT 1 FROM {} WHERE id = %s FOR UPDATE").format(sql.Identifier(table))


@contextmanager
def row_locked_by_another_session(table: str, pk: object) -> Iterator[None]:
    """``SELECT … FOR UPDATE`` on one row from another session, released when the block ends."""
    holder = _second_session()
    try:
        with holder.cursor() as cursor:
            cursor.execute(_lock_row(table), [pk])
        yield
    finally:
        holder.rollback()
        holder.close()


def assert_no_row_locked(*tables: str) -> None:
    """Fail when a transaction open on another session still holds a row lock on any of these tables."""
    holder = _second_session()
    try:
        with holder.cursor() as cursor:
            for table in tables:
                try:
                    cursor.execute(sql.SQL("SELECT 1 FROM {} FOR UPDATE NOWAIT").format(sql.Identifier(table)))
                except psycopg2.errors.LockNotAvailable:
                    pytest.fail(f"{table} has a row locked by an open transaction")
    finally:
        holder.rollback()
        holder.close()


def release_row_after(table: str, pk: object, *, seconds: float = HOLD_SECONDS) -> threading.Timer:
    """Lock one row from another session now and let it go after *seconds*; the timer is already started."""
    holder = _second_session()
    with holder.cursor() as cursor:
        cursor.execute(_lock_row(table), [pk])

    def release() -> None:
        holder.rollback()
        holder.close()

    timer = threading.Timer(seconds, release)
    timer.start()
    return timer


@contextmanager
def lock_timeout_of(milliseconds: int) -> Iterator[None]:
    """The default connection waits this long for a lock before it fails with a transient lock error."""
    with connection.cursor() as cursor:
        cursor.execute(f"SET lock_timeout = {int(milliseconds)}")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET lock_timeout")


@contextmanager
def table_locked_by_another_session(table: str) -> Iterator[None]:
    """``ACCESS EXCLUSIVE`` on one table from another session, so every statement on it waits for the lock."""
    holder = _second_session()
    try:
        with holder.cursor() as cursor:
            cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.Identifier(table)))
        yield
    finally:
        holder.rollback()
        holder.close()
