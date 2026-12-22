"""Django-free writer for the control database's config store, used by gate self-rescue.

The writer targets the control database its URL's home resolves. Its outcome retains the
target (with no credential) and the failure so the CLI can report what happened.
"""

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

import psycopg2
import psycopg2.extensions

from teatree.config.control_database import (
    ControlDatabaseUrlError,
    connection_keywords,
    control_db_url,
    databases,
    describe_target,
)
from teatree.config.enums import SettingChangeAction
from teatree.config.value_visibility import MASKED, withholds_value
from teatree.config.write_authority import review_write_refusal_for_connection
from teatree.config.write_validation import ConfigWriteValue

_GLOBAL_SCOPE = ""
_CONNECT_TIMEOUT_SECONDS = 10
_LOCK_TIMEOUT = "30s"
_WRITER = "cold-writer"

_UPSERT = (
    "INSERT INTO teatree_config_setting "
    "(scope, key, value, created_at, updated_at, seeded_by, written_by, seed_value) "
    "VALUES (%s, %s, %s::jsonb, %s, %s, '', %s, NULL) "
    "ON CONFLICT (scope, key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at, "
    "seeded_by=EXCLUDED.seeded_by, written_by=EXCLUDED.written_by, seed_value=EXCLUDED.seed_value"
)


class WriteResult(Enum):
    """Whether the write committed, lacked a usable DB, or failed after finding the table."""

    WROTE = "wrote"
    NO_DB_TIER = "no_db_tier"
    WRITE_FAILED = "write_failed"


@dataclass(frozen=True, slots=True)
class WriteOutcome:
    result: WriteResult
    db: str
    detail: str = ""


def write_setting(
    key: str,
    value: ConfigWriteValue,
    *,
    scope: str = _GLOBAL_SCOPE,
    env: Mapping[str, str] = os.environ,
    db_url: str | None = None,
) -> WriteOutcome:
    """Write one setting and return the target DB plus the result."""
    url = db_url if db_url is not None else control_db_url(env)
    target = describe_target(url)
    if not url:
        return WriteOutcome(WriteResult.NO_DB_TIER, target, "no control database URL is set")
    try:
        if reason := review_write_refusal_for_connection(databases(url)["default"], env=env):
            raise ValueError(reason)
        keywords = connection_keywords(url, connect_timeout=_CONNECT_TIMEOUT_SECONDS, lock_timeout=_LOCK_TIMEOUT)
    except ControlDatabaseUrlError as error:
        return WriteOutcome(WriteResult.NO_DB_TIER, target, str(error))
    try:
        connection = psycopg2.connect(**keywords)
    except psycopg2.Error as error:
        return WriteOutcome(WriteResult.NO_DB_TIER, target, str(error).strip())
    try:
        result, detail = _write_classified(connection, scope, key, value)
    finally:
        connection.close()
    return WriteOutcome(result, target, detail)


def _write_classified(
    connection: psycopg2.extensions.connection, scope: str, key: str, value: object
) -> tuple[WriteResult, str]:
    """Probe the table, then commit the value and its audit row as ONE transaction."""
    try:
        with connection.cursor() as cursor:
            if not _table_present(cursor, "teatree_config_setting"):
                return WriteResult.NO_DB_TIER, "no teatree_config_setting table"
            cursor.execute(
                "SELECT value, (seeded_by <> '' OR seed_value IS NOT NULL OR written_by <> %s) "
                "FROM teatree_config_setting WHERE scope=%s AND key=%s FOR UPDATE",
                (_WRITER, scope, key),
            )
            previous = cursor.fetchone()
            now = datetime.now(tz=UTC)
            cursor.execute(_UPSERT, (scope, key, json.dumps(value), now, now, _WRITER))
            if previous is None or previous[0] != value or previous[1]:
                _write_audit_row(cursor, scope, key, value, old=None if previous is None else previous[0])
        connection.commit()
    except psycopg2.Error as error:
        connection.rollback()
        return WriteResult.WRITE_FAILED, str(error).strip()
    return WriteResult.WROTE, ""


def _table_present(cursor: psycopg2.extensions.cursor, table: str) -> bool:
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
    row = cursor.fetchone()
    return row is not None and bool(row[0])


def _audit_old_json(key: str, old: object) -> str | None:
    if old is None:
        return None
    return json.dumps(MASKED) if withholds_value(key, old) else json.dumps(old)


def _write_audit_row(cursor: psycopg2.extensions.cursor, scope: str, key: str, value: object, *, old: object) -> None:
    if not _table_present(cursor, "teatree_config_setting_change"):
        sys.stderr.write("WARNING: config audit table is absent; rescue write has no audit row\n")
        return
    new_json = json.dumps(MASKED if withholds_value(key, value) else value)
    cursor.execute("SAVEPOINT audit_row")
    try:
        cursor.execute(
            "INSERT INTO teatree_config_setting_change "
            "(scope, key, action, old_value, new_value, written_by, changed_at) "
            "VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)",
            (
                scope,
                key,
                SettingChangeAction.SET.value,
                _audit_old_json(key, old),
                new_json,
                _WRITER,
                datetime.now(tz=UTC),
            ),
        )
    except psycopg2.Error as error:
        cursor.execute("ROLLBACK TO SAVEPOINT audit_row")
        sys.stderr.write(f"WARNING: config audit row could not be written: {error}\n")
    finally:
        cursor.execute("RELEASE SAVEPOINT audit_row")
