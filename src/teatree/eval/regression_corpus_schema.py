"""The regression corpus's own fresh DB and its schema pre-flight.

The corpus's ORM-backed checks (``Worktree``/``Ticket``/``MergeClear`` create)
assert gate behaviour, not the host's state, so :func:`fresh_corpus_db` points
them at an empty temp DB rather than the ambient one, whose migration state the
diff does not control.

The pre-flight applies pending migrations in-process via the existing
sanctioned :func:`teatree.core.gates.schema_guard.migrate_self_db`
(idempotent, non-destructive, runs against the exact connection the checks
read), so a migration-adding PR never breaks the lane again. A migrate failure
fails the corpus LOUD (fail-closed) — never a silent pass against a
half-migrated DB. Split out of ``regression_corpus`` to keep that module under
the module-health LOC cap.
"""

from collections.abc import Generator
from contextlib import contextmanager
from uuid import uuid4

from django.db import connection

from teatree.eval.regression_corpus_models import CheckResult, RegressionCheck

SCHEMA_PREFLIGHT = RegressionCheck(
    failure_class="pinned-regressions lane survives a runtime-schema migration",
    invariant=(
        "the corpus migrates the runtime self-DB current before its ORM checks, "
        "so a migration-adding PR never reds the pre-push lane with OperationalError"
    ),
    predicate=lambda: True,  # never invoked — the pre-flight runs migrate_self_db directly.
    needs_db=True,
)


@contextmanager
def fresh_corpus_db() -> Generator[str]:
    """Point the default connection at a fresh scratch schema the pre-flight migrates, then drop it.

    The schema lives in the configured database but is invisible to every other session's
    ``search_path``, so no live row is touched; the yielded name lets a predicate reach it from a
    second connection.
    """
    schema = f"t3_corpus_{uuid4().hex[:12]}"
    original = connection.settings_dict["OPTIONS"]
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {schema}")
    connection.close()
    connection.settings_dict["OPTIONS"] = {
        **original,
        "options": f"{original.get('options', '')} -c search_path={schema}".strip(),
    }
    try:
        yield schema
    finally:
        connection.close()
        connection.settings_dict["OPTIONS"] = original
        with connection.cursor() as cursor:
            cursor.execute(f"DROP SCHEMA {schema} CASCADE")


def migrate_self_db() -> list[str]:
    """Apply pending migrations to the runtime-resolved self-DB (patchable seam).

    Thin binding of :func:`teatree.core.gates.schema_guard.migrate_self_db` so
    the corpus's pre-flight has one name to call (and tests one name to patch).
    """
    from teatree.core.gates.schema_guard import migrate_self_db as _migrate

    return _migrate()


def schema_preflight_result() -> CheckResult:
    """Migrate the runtime self-DB current; a migrate failure fails the corpus loud.

    Returns a GREEN :class:`CheckResult` when the schema is current (or was
    migrated to current), and a RED one carrying the failure when the in-process
    migrate raises — fail-closed, never a silent pass against a half-migrated DB.
    """
    from teatree.core.gates.schema_guard import SelfDbMigrationError

    try:
        migrate_self_db()
    except SelfDbMigrationError as exc:
        return CheckResult(check=SCHEMA_PREFLIGHT, ok=False, skipped=False, detail=str(exc))
    return CheckResult(check=SCHEMA_PREFLIGHT, ok=True, skipped=False, detail="")


def skipped_preflight_result(reason: str) -> CheckResult:
    """Report the pre-flight as not-run without touching the database.

    Omitting the row entirely is what made a failed migration pass *silently*: with no
    row, neither a renderer nor a caller could tell the pre-flight had been meant to run
    at all. Naming it as skipped costs nothing — building the row opens no connection, so
    the topology guard still runs strictly before anything reaches the DB.
    """
    return CheckResult(check=SCHEMA_PREFLIGHT, ok=True, skipped=True, detail=reason)


__all__ = [
    "SCHEMA_PREFLIGHT",
    "fresh_corpus_db",
    "migrate_self_db",
    "schema_preflight_result",
    "skipped_preflight_result",
]
