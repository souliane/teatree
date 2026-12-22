"""Keep the migrated seed rows of a worker's test database across tests that flush it.

A migration seeds the loop, prompt and preset rows. A transactional test ends with a flush that empties every table,
so the next test on that worker would find none of them. The rows are copied out once the database is migrated and
copied back after every test that flushes. Content types and permissions are not kept: the flush's own
``post_migrate`` recreates them. A reused database is first emptied and seeded again by its migrations, so rows a
stopped run committed are never copied out as seed.
"""

import io
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.db.backends.utils import CursorWrapper
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import RunPython
from django.test import TestCase, TransactionTestCase
from psycopg2 import sql
from pytest_django import DjangoDbBlocker
from pytest_django.plugin import blocking_manager_key

from tests.db_alias import migrated_template, worker_database

RECREATED_BY_THE_FLUSH = frozenset({"django_content_type", "auth_permission", "django_migrations"})
FIRST_PARTY = "teatree."
SEED_KEY = pytest.StashKey["SeedSnapshot"]()


def _statement(cursor: CursorWrapper, template: str, *tables: str) -> str:
    names = [sql.Identifier(table) for table in tables]
    return sql.SQL(template).format(sql.SQL(", ").join(names)).as_string(cursor.cursor)


@dataclass(frozen=True, slots=True)
class SeedSnapshot:
    database: str
    copies: dict[str, str]

    @classmethod
    def of_the_migrated_database(cls) -> "SeedSnapshot":
        copies: dict[str, str] = {}
        with connection.cursor() as cursor:
            for table in connection.introspection.table_names():
                if table in RECREATED_BY_THE_FLUSH:
                    continue
                cursor.execute(_statement(cursor, "SELECT EXISTS (SELECT 1 FROM {})", table))
                if cursor.fetchone()[0]:
                    buffer = io.StringIO()
                    cursor.copy_expert(_statement(cursor, "COPY {} TO STDOUT", table), buffer)
                    copies[table] = buffer.getvalue()
        return cls(connection.settings_dict["NAME"], copies)

    def restore(self) -> None:
        if not self.copies or connection.settings_dict["NAME"] != self.database:
            return
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(_statement(cursor, "TRUNCATE {} RESTART IDENTITY CASCADE", *self.copies))
            for table, text in self.copies.items():
                cursor.copy_expert(_statement(cursor, "COPY {} FROM STDIN", table), io.StringIO(text))
                cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", (table,))
                if (sequence := cursor.fetchone()[0]) is not None:
                    cursor.execute(
                        _statement(cursor, "SELECT setval(%s, (SELECT max(id) FROM {}))", table), (sequence,)
                    )


def select_worker_database(item: pytest.Item) -> None:
    """pytest-django skips the default alias for a bare django_db_setup request.

    These tests change connections or databases and need the worker outside a wrapping transaction.
    """
    fixtures = getattr(item, "fixturenames", ())
    cls = getattr(item, "cls", None)
    if "django_db_setup" not in fixtures or (cls is not None and issubclass(cls, TransactionTestCase)):
        return
    if not {"db", "transactional_db", "live_server"}.intersection(fixtures):
        item.add_marker(pytest.mark.django_db(transaction=True))


def flushes_the_database(item: pytest.Item) -> bool:
    """A transactional test, which pytest-django ends with a flush of every table."""
    cls = getattr(item, "cls", None)
    if cls is not None and issubclass(cls, TransactionTestCase):
        return not issubclass(cls, TestCase)
    marker = item.get_closest_marker("django_db")
    transactional = marker is not None and bool(
        marker.kwargs.get("transaction") or marker.kwargs.get("reset_sequences")
    )
    return transactional or "transactional_db" in getattr(item, "fixturenames", ())


def capture_seed(config: pytest.Config) -> None:
    worker_database()
    _reset_to_what_the_migrations_make()
    config.stash[SEED_KEY] = SeedSnapshot.of_the_migrated_database()


def _reset_to_what_the_migrations_make() -> None:
    call_command("flush", interactive=False, verbosity=0)
    loader = MigrationLoader(connection)
    plan = dict.fromkeys(node for leaf in loader.graph.leaf_nodes() for node in loader.graph.forwards_plan(leaf))
    with connection.schema_editor() as editor:
        for node in plan:
            migration = loader.graph.nodes[node]
            seeds = [op for op in migration.operations if isinstance(op, RunPython)]
            if seeds and type(migration).__module__.startswith(FIRST_PARTY):
                apps = loader.project_state(node).apps
                for seed in seeds:
                    seed.code(apps, editor)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    try:
        yield
    finally:
        if SEED_KEY in item.config.stash and flushes_the_database(item):
            with item.config.stash[blocking_manager_key].unblock():
                item.config.stash[SEED_KEY].restore()


@pytest.fixture(scope="session")
def worker_template_built(django_db_setup: None, django_db_blocker: DjangoDbBlocker) -> str:
    """The worker's migrated template, built before a test class's database guard would refuse its connection."""
    with django_db_blocker.unblock():
        return migrated_template()


@pytest.fixture
def child_database(db: None, worker_template_built: str) -> str:
    """Request db so pytest-django selects default even when only a child session test is collected."""
    return worker_template_built
