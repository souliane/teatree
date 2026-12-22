"""Private databases for the tests that must not touch the worker's own ``default`` test database.

A private PostgreSQL database is a copy of one migrated template, cut with ``CREATE DATABASE ... TEMPLATE`` and
registered under its own alias, so a test may reverse-migrate it, hold its locks or empty it without disturbing the
``default`` the rest of the worker's tests share. The template is migrated once per worker, on first use.

:func:`run_racing_threads` serves the tests that race the real locking primitive from real threads: see its docstring.
"""

import gc
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

import psycopg2
from django.core.management import call_command
from django.db import connections
from django.db.backends.utils import truncate_name
from psycopg2 import sql

from tests.pg_engine.databases import databases_of_the_test_url


class RouteAllToAlias:
    """Send every unscoped ORM query to ``alias``: a migration's ``RunPython`` step reads ``default`` otherwise."""

    def __init__(self, alias: str) -> None:
        self.alias = alias

    def db_for_read(self, model: type, **hints: object) -> str:
        return self.alias

    def db_for_write(self, model: type, **hints: object) -> str:
        return self.alias


TEMPLATE_SUFFIX = "_tpl"
TEST_DATABASE_PREFIX = "test_"
_built_templates: set[str] = set()


def _execute_on_the_server(statement: sql.Composable) -> None:
    settings = connections["default"].settings_dict
    server = psycopg2.connect(
        dbname="postgres",
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
    )
    server.autocommit = True
    try:
        with server.cursor() as cursor:
            cursor.execute(statement)
    finally:
        server.close()


def _create(name: str, *, template: str = "") -> None:
    statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    if template:
        statement = sql.SQL("{} TEMPLATE {}").format(statement, sql.Identifier(template))
    _execute_on_the_server(statement)


def _drop(name: str) -> None:
    _execute_on_the_server(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def register_alias(alias: str, database_name: str) -> None:
    settings = dict(connections["default"].settings_dict)
    settings["NAME"] = database_name
    settings["TEST"] = {**settings["TEST"], "NAME": database_name}
    connections.databases[alias] = settings


def unregister_alias(alias: str) -> None:
    if alias in connections:
        connections[alias].close()
        del connections[alias]
    connections.databases.pop(alias, None)


@contextmanager
def default_aimed_at(database: str, *, template: str = "") -> Iterator[None]:
    """Aim ``default`` at *database*, created empty or as a copy of *template*, then back; it is dropped after."""
    settings = connections["default"].settings_dict
    original = settings["NAME"]
    _drop(database)
    _create(database, template=template)
    connections["default"].close()
    settings["NAME"] = database
    try:
        yield
    finally:
        connections["default"].close()
        settings["NAME"] = original
        _drop(database)


def _beside_the_worker(suffix: str) -> str:
    return truncate_name(f"{connections['default'].settings_dict['NAME']}{suffix}", 63)


def empty_default_database() -> AbstractContextManager[None]:
    """Aim ``default`` at a database with no table for the block, then back at the worker's own."""
    return default_aimed_at(_beside_the_worker("_empty"))


def migrated_default_copy() -> AbstractContextManager[None]:
    """Aim ``default`` at a copy of the migrated template, which a test may unapply or break; the worker's own stays."""
    return default_aimed_at(_beside_the_worker("_copy"), template=migrated_template())


def unmigrate_core(database: str = "default", *, to: str = "zero") -> None:
    call_command("migrate", "core", to, "--no-input", database=database, verbosity=0)
    # Rendered historical models live until a full collection, and every later migrate walks their FSM receivers.
    gc.collect()


def worker_database() -> str:
    name = str(connections["default"].settings_dict["NAME"])
    if not name.startswith(TEST_DATABASE_PREFIX) or name == databases_of_the_test_url()["default"]["NAME"]:
        message = "pytest-django has not selected the worker's test database"
        raise RuntimeError(message)
    return name


def migrated_template() -> str:
    """The worker's own migrated template; refused before pytest-django has given the worker its test database.

    Build it before a test class's database guard is up (the ``worker_template_built`` fixture): the guard refuses the
    connection the build needs.
    """
    from django.test import override_settings

    name = worker_database()
    template = truncate_name(f"{name}{TEMPLATE_SUFFIX}", 63)
    if template in _built_templates:
        return template
    _drop(template)
    _create(template)
    register_alias("template_build", template)
    try:
        with override_settings(DATABASE_ROUTERS=[RouteAllToAlias("template_build")]):
            call_command("migrate", "--no-input", database="template_build", verbosity=0)
    finally:
        unregister_alias("template_build")
    _built_templates.add(template)
    return template


@contextmanager
def private_databases() -> Iterator[Callable[[], str]]:
    """Yield a factory of aliases, each a fresh migrated copy; every one is dropped when the block ends."""
    template = migrated_template()
    created: list[tuple[str, str]] = []

    def new_alias() -> str:
        alias = f"private_{uuid.uuid4().hex[:12]}"
        name = truncate_name(f"{template}_{alias}", 63)
        _create(name, template=template)
        register_alias(alias, name)
        created.append((alias, name))
        return alias

    try:
        yield new_alias
    finally:
        for alias, name in created:
            unregister_alias(alias)
            _drop(name)


def run_racing_threads[T](work: Callable[[int], T], count: int, *, timeout: float = 15.0) -> list[T]:
    """Run ``work(idx)`` in ``count`` real threads and return the results in index order.

    A worker's exception is re-raised to the caller rather than left as a
    missing entry. The runners this replaces collected into a dict and read
    misses back through a default, so two threads dying on a schema gap returned
    ``['', '']`` — which reads as a decision the code under test made, and was
    filed as a mutual-exclusion regression against what was a stale test fixture.
    Only the lowest-indexed failure can be re-raised, so
    each worker's traceback is logged before that choice discards the rest.

    Ordering between the workers is the caller's business: each site builds its
    own ``threading.Barrier`` inside ``work``, because where the barrier sits
    relative to a stale read is the very thing some of them are pinning.
    """
    results: dict[int, T] = {}
    errors: dict[int, Exception] = {}

    def runner(idx: int) -> None:
        try:
            results[idx] = work(idx)
        except Exception as exc:
            logging.getLogger(__name__).debug("racing worker %d failed", idx, exc_info=exc)
            errors[idx] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=runner, args=(idx,)) for idx in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    if errors:
        raise errors[min(errors)]
    missing = [idx for idx in range(count) if idx not in results]
    if missing:
        msg = f"worker {missing[0]} did not finish within {timeout}s"
        raise TimeoutError(msg)
    return [results[idx] for idx in range(count)]
