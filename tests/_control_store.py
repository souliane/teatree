"""A control database the Django-free readers and writers can reach, for the tests that drive them.

A cold read or write opens a connection of its own through the control database URL, so the rows a test seeds must be
COMMITTED where a second connection sees them: a Django test's own transaction would hide them. They live in one
empty copy of the worker's migrated tables, kept in a schema beside ``public`` and emptied after every test, so a cold
read never sees what the Django side of the same test wrote. The migration ledger is not copied: a second one would
stand beside the worker's own in every dump of its database.
"""

import json
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from unittest import TestCase
from unittest.mock import patch

import psycopg2
import pytest
from django.db import connections
from django.db.migrations.recorder import MigrationRecorder

from teatree.config.control_database import URL_SETTING
from tests._database_url import database_url_of

SCHEMA = "cold_store"
GLOBAL_SCOPE = ""


def _connect(settings: dict[str, object]) -> psycopg2.extensions.connection:
    connection = psycopg2.connect(
        dbname=str(settings["NAME"]),
        user=str(settings["USER"]),
        password=str(settings["PASSWORD"]),
        host=str(settings["HOST"]),
        port=str(settings["PORT"]),
    )
    connection.autocommit = True
    return connection


@dataclass(frozen=True, slots=True)
class ControlStore:
    """The cold copy of the worker's test database, addressed by the URL a cold reader is given."""

    url: str
    settings: dict[str, object]

    def execute(self, sql: str, parameters: Sequence[object] = ()) -> None:
        connection = _connect(self.settings)
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"SET search_path TO {SCHEMA}")
                cursor.execute(sql, parameters or None)
        finally:
            connection.close()

    def rows(self, sql: str, parameters: Sequence[object] = ()) -> list[tuple[object, ...]]:
        connection = _connect(self.settings)
        try:
            with connection.cursor() as cursor:
                cursor.execute(f"SET search_path TO {SCHEMA}")
                cursor.execute(sql, parameters or None)
                return cursor.fetchall()
        finally:
            connection.close()

    def set_setting(self, key: str, value: object, *, scope: str = GLOBAL_SCOPE) -> None:
        self.execute(
            "INSERT INTO teatree_config_setting (scope, key, value, created_at, updated_at, seeded_by, written_by) "
            "VALUES (%s, %s, %s::jsonb, now(), now(), '', '') "
            "ON CONFLICT (scope, key) DO UPDATE SET value = EXCLUDED.value",
            (scope, key, json.dumps(value)),
        )

    def set_settings(self, rows: dict[str, object], *, scope: str = GLOBAL_SCOPE) -> None:
        for key, value in rows.items():
            self.set_setting(key, value, scope=scope)

    def setting(self, key: str, *, scope: str = GLOBAL_SCOPE) -> object:
        found = self.rows("SELECT value FROM teatree_config_setting WHERE scope = %s AND key = %s", (scope, key))
        return found[0][0] if found else None

    def empty(self) -> None:
        self.execute(
            """
            DO $$ DECLARE t text; found boolean; BEGIN
              FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'cold_store' LOOP
                EXECUTE format('SELECT EXISTS (SELECT 1 FROM cold_store.%I)', t) INTO found;
                IF found THEN EXECUTE format('TRUNCATE cold_store.%I RESTART IDENTITY', t); END IF;
              END LOOP;
            END $$
            """
        )


_CLONE = """
DO $$ DECLARE t text; BEGIN
  EXECUTE 'DROP SCHEMA IF EXISTS __SCHEMA__ CASCADE';
  EXECUTE 'CREATE SCHEMA __SCHEMA__';
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> '__LEDGER__' LOOP
    EXECUTE format('CREATE TABLE __SCHEMA__.%I (LIKE public.%I INCLUDING DEFAULTS INCLUDING IDENTITY
      INCLUDING CONSTRAINTS INCLUDING INDEXES)', t, t);
  END LOOP;
END $$
""".replace("__SCHEMA__", SCHEMA)
_provisioned: set[str] = set()


def provision_control_store() -> ControlStore:
    """The empty cold schema of the worker's test database, built on first use."""
    settings = dict(connections["default"].settings_dict)
    if (name := str(settings["NAME"])) not in _provisioned:
        connection = _connect(settings)
        try:
            with connection.cursor() as cursor:
                cursor.execute(_CLONE.replace("__LEDGER__", MigrationRecorder.Migration._meta.db_table))
        finally:
            connection.close()
        _provisioned.add(name)
    return ControlStore(f"{database_url_of(settings)}?options=-c%20search_path%3D{SCHEMA}", settings)


@pytest.fixture
def control_store(db: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[ControlStore]:
    """An empty, reachable control database every cold reader and writer of this test resolves through its URL."""
    store = provision_control_store()
    monkeypatch.setenv(URL_SETTING, store.url)
    yield store
    store.empty()


def bound_control_store(case: TestCase) -> ControlStore:
    """The same store for a ``unittest`` case: its URL is in the environment until the case ends."""
    store = provision_control_store()
    case.enterContext(patch.dict(os.environ, {URL_SETTING: store.url}))
    case.addCleanup(store.empty)
    return store
