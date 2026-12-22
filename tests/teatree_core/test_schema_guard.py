"""Self-DB schema pre-flight on the sanctioned merge path.

Before, `t3 teatree ticket clear`/`merge` called the ORM with no
schema check, so an unmigrated self-DB (missing `teatree_merge_clear`)
surfaced a raw `django.db.utils.OperationalError: no such table`
traceback. Since a hook refuses raw `gh pr merge`, that opaque failure
blocked the entire merge pipeline.

First converted that into a refusal with a remediation that asked
the operator to run `t3 teatree db migrate` by hand. The loop is
closed: when the live editable install advances over a new migration the
self-DB falls behind, and the next sanctioned operation now self-heals
by applying the pending self-DB migrations in place (the same
non-destructive forward-only `migrate_self_db` the manual command runs)
before proceeding. A migrate that itself fails still fails LOUD with the
actionable remediation. These tests pin the self-heal behaviour and the
read-only doctor surfacing (the doctor reports the gap, it does not
heal).

Tests that exercise a function accepting an explicit ``alias`` argument
(``pending_migrations``, ``migrate_self_db``, ``require_current_schema``,
``doctor_check_self_db_migrations``) drive their stale/restore cycle
against a **private PostgreSQL alias**, a copy of the migrated template. The
tests that exercise a sanctioned command (`ticket clear`, `ticket merge`,
`review record`) or the `t3 doctor check` aggregator reach ``DEFAULT_DB_ALIAS``
with no alias parameter, so they aim ``default`` itself at such a copy for the
test (``tests.db_alias.migrated_default_copy``): the worker's own database, which
every other test of the worker reuses, is never unapplied.
"""

import io
import weakref
from contextlib import redirect_stdout
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import OperationalError, ProgrammingError, connection
from django.db.migrations.loader import MigrationLoader
from django.db.utils import ConnectionDoesNotExist
from django.test import TransactionTestCase
from django_fsm import FSMField
from pytest_django import DjangoDbBlocker

from teatree.cli.doctor import run_doctor_checks as doctor_check
from teatree.core.gates.schema_guard import (
    SelfDbMigrationError,
    doctor_check_self_db_migrations,
    pending_migrations,
    require_current_schema,
)
from teatree.core.models import MergeClear
from tests.db_alias import migrated_default_copy, unmigrate_core
from tests.teatree_core._migration_graph import core_head_migration
from tests.teatree_core.conftest import SchemaGuardAlias


def _unapply_initial_migration() -> None:
    """Reproduce the self-DB symptom against the core graph, minimally.

    Drop the ``teatree_merge_clear`` table and un-record EVERY ``core`` migration
    from the ledger so the table is absent *and* the ``django_migrations`` ledger
    has no record of the migrations — precisely what ``MigrationExecutor``
    inspects to report a pending migration. Un-recording only ``0001_postgres_start``
    would not surface a pending migration once a later leaf (``0002…``) is still
    recorded applied: ``migration_plan`` to that recorded leaf is empty. Clearing
    the whole core ledger makes the plan report the unapplied chain (``0001_postgres_start``
    first). The other core tables are left in place: the narrowest mutation that
    still reproduces the symptom for `doctor_check()`, the `t3 doctor check`
    aggregator, which reads ``DEFAULT_DB_ALIAS`` only.
    """
    with connection.schema_editor() as editor:
        editor.delete_model(MergeClear)
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM django_migrations WHERE app = 'core'")


class PendingMigrationsTest(TransactionTestCase):
    def test_returns_empty_when_schema_current(self) -> None:
        assert pending_migrations() == []

    def test_require_current_schema_is_noop_when_current(self) -> None:
        require_current_schema()  # must not raise


# Every test here calls ``make_stale()`` — a reverse-migrate of ``core`` to
# ``zero`` on a copy of the migrated template (several seconds single-core),
# and the heal re-applies the chain. Under maximum ``-n auto --cov --doctest-modules``
# parallel contention that exceeds the global 60s ``pytest-timeout``, so the
# genuinely-slow migrations get a scoped bump; the global timeout stays
# 60s as the hang-detector for all other tests.
# CI pytest-core, 54 runs 09-27..30: p50 146 s, 32 timeouts at 240 s; 480 s is ~1.45x the 331 s 2-pass peak.
@pytest.mark.timeout(480)
class TestSchemaGuardOnPrivateAlias:
    """Read-only / self-heal surfaces exercised against a private alias.

    Every function under test here (``pending_migrations``, ``require_current_
    schema``, ``doctor_check_self_db_migrations``) accepts an explicit
    ``alias`` argument, so each test drives its own throwaway PostgreSQL
    database (via the shared ``schema_guard_alias`` fixture)
    reverse-migrated to ``zero`` — never the shared ``default`` connection
    every other test in the xdist worker reuses. A crashed reverse-migrate/
    restore cycle here can corrupt only the one database the fixture created,
    which it drops itself.
    """

    def test_the_stale_alias_leaves_no_model_state_an_earlier_migrate_rendered(
        self, schema_guard_alias: SchemaGuardAlias
    ) -> None:
        rendered = MigrationLoader(None, ignore_no_migrations=True).project_state().apps
        earlier = [
            weakref.ref(field)
            for models in rendered.all_models.values()
            for model in models.values()
            for field in model._meta.local_fields
            if isinstance(field, FSMField)
        ]
        del rendered

        schema_guard_alias.make_stale()

        assert earlier
        assert [ref for ref in earlier if ref() is not None] == []

    def test_raw_orm_call_would_fail_with_operationalerror(self, schema_guard_alias: SchemaGuardAlias) -> None:
        alias = schema_guard_alias.make_stale()
        # Anchor: before any heal the ORM raises the raw, opaque error this
        # whole module exists to replace.
        with pytest.raises(ProgrammingError, match='relation "teatree_merge_clear" does not exist'):
            MergeClear.objects.using(alias).count()

    def test_doctor_surface_fails_and_names_pending_migrations(self, schema_guard_alias: SchemaGuardAlias) -> None:
        alias = schema_guard_alias.make_stale()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            result = doctor_check_self_db_migrations(alias)
        assert result is False
        out = buffer.getvalue()
        assert "unapplied migration" in out
        # A fresh/zero DB applies the current head (the squash replaces the range it
        # collapses), so the doctor names ``core.<head>`` — derived from disk so a
        # future squash/leaf never re-breaks this.
        assert core_head_migration() in out

    def test_migrate_failure_fails_loud_with_remediation(self, schema_guard_alias: SchemaGuardAlias) -> None:
        alias = schema_guard_alias.make_stale()
        # When the heal itself fails, the gate must fail LOUD with the
        # actionable remediation — never silently swallow a half-migrated DB.
        with (
            patch(
                "teatree.core.gates.schema_guard.migrate_self_db",
                side_effect=SelfDbMigrationError("migrate exploded mid-apply"),
            ),
            pytest.raises(SelfDbMigrationError) as exc,
        ):
            require_current_schema(alias)
        message = str(exc.value)
        assert "unapplied migration" in message
        assert "t3 <overlay> db migrate" in message
        assert "migrate exploded mid-apply" in message

    def test_require_current_schema_auto_applies_then_proceeds(self, schema_guard_alias: SchemaGuardAlias) -> None:
        alias = schema_guard_alias.make_stale()
        assert pending_migrations(alias), "guard precondition: the self-DB must be behind for this test"
        with pytest.raises(ProgrammingError, match='relation "teatree_merge_clear" does not exist'):
            MergeClear.objects.using(alias).count()  # behind: the table genuinely does not exist

        require_current_schema(alias)  # heals in place — must not raise

        assert pending_migrations(alias) == [], "the pending migrations should have been applied"
        assert MergeClear.objects.using(alias).count() == 0  # healed: the table is now usable


# Measured idle on an 8-core box: 7.3s in ``setUp`` and 1.5s in the call. The narrow
# unapply of the initial migration on the private copy ``default`` is aimed at dominates
# — the aggregation the body asserts costs comparatively little in-process — and neither
# part can be stubbed away, since the migration gap IS the precondition and the aggregate
# IS the subject. ~9s clears the global 60s ``pytest-timeout`` alone and does not under
# CI's 12-way shard matrix, where contention has taken it past 60s.
# Scoped bump for the same reason as ``BehindSelfDbSelfHealsTest`` below; the
# global 60s stays as the hang-detector everywhere else.
@pytest.mark.timeout(240)
@pytest.mark.usefixtures("worker_template_built")
class BehindSelfDbReportingTest(TransactionTestCase):
    """The doctor aggregator on a ``default`` that is behind.

    ``t3 doctor check`` (the aggregator, not the schema-guard-specific
    ``doctor_check_self_db_migrations`` it wraps) has no ``alias`` parameter —
    it always inspects ``DEFAULT_DB_ALIAS`` — so ``default`` is aimed at a
    private copy and that copy is put behind (one table dropped, one app's
    ledger rows cleared, see ``_unapply_initial_migration``).
    """

    def setUp(self) -> None:
        self.enterContext(migrated_default_copy())
        _unapply_initial_migration()

    def test_doctor_check_command_aggregates_pending_migrations(self) -> None:
        # The `t3 doctor check` aggregation wires the schema-guard surface
        # into its pass/fail result, so the gap shows at session start.
        buffer = io.StringIO()
        with (
            patch("teatree.cli.doctor.run_checks._check_teatree_mcp_liveness", return_value=True),
            redirect_stdout(buffer),
        ):
            ok = doctor_check()
        assert ok is False
        assert "unapplied migration" in buffer.getvalue()


# Each test drives a real backward ``migrate core zero`` in ``setUp`` and a full
# forward heal, on the private copy ``default`` is aimed at — several seconds
# single-core that exceeds the global 60s ``pytest-timeout`` under maximum
# parallel contention. Scoped bump for the genuinely-slow migrations; the
# global 60s stays as the hang-detector everywhere else.
def _refusal_text(*args: object, **kwargs: object) -> str:
    """Whatever the command refused with, whichever seam carried it.

    A refusal reaches the shell as ``SystemExit``, so the reason is on stderr
    rather than in a returned ``{"error": …}``; both shapes are read here so the
    assertion is about the reason, never about how the command stopped.
    """
    err = io.StringIO()
    try:
        result = call_command(*args, stderr=err, **kwargs)
    except SystemExit:
        return err.getvalue()
    return str(cast("dict[str, object]", result).get("error", ""))


# CI pytest-core, 54 runs 09-27..30: p50 148 s, peak 331 s, 13 timeouts at 240 s; 480 s is ~1.45x that peak.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("opened_gitlab_forge", "running_clone_on_gitlab")
@pytest.mark.usefixtures("worker_template_built")
class BehindSelfDbSelfHealsTest(TransactionTestCase):
    """The sanctioned commands, each on a ``default`` that is behind.

    ``ticket clear``, ``ticket merge`` and ``review record`` call
    ``require_current_schema()`` with no ``alias`` argument — they always
    self-heal ``DEFAULT_DB_ALIAS``. Testing their self-heal integration for
    real (a keystone merge advanced the install over a migration)
    aims ``default`` at a private copy put genuinely behind by a real backward
    `migrate core zero` (every core table dropped, ledger cleared) — the state
    a real ``migrate`` can heal, unlike the cheap symptom reproduction above.
    """

    def setUp(self) -> None:
        self.enterContext(migrated_default_copy())
        unmigrate_core()

    def test_ticket_clear_command_proceeds_past_schema_gate(self) -> None:
        refusal = _refusal_text(
            "ticket",
            "clear",
            866,
            "statusline-stale-wakeup",
            reviewed_sha="29f0a77a4fd03bd281b23e53cfc47ea9a928620b",
            reviewer_identity="coldrev-866",
            blast_class="logic",
        )
        # The clear proceeds past the schema gate; whatever its outcome, it
        # is never the unapplied-migration refusal.
        assert "unapplied migration" not in refusal
        assert pending_migrations() == []

    def test_ticket_merge_command_proceeds_past_schema_gate(self) -> None:
        assert "unapplied migration" not in _refusal_text("ticket", "merge", 1)
        assert pending_migrations() == []

    def test_review_record_command_proceeds_past_schema_gate(self) -> None:
        refusal = _refusal_text(
            "review",
            "record",
            866,
            "souliane/teatree",
            reviewed_sha="29f0a77a4fd03bd281b23e53cfc47ea9a928620b",
            reviewer_identity="coldrev-866",
        )
        assert "unapplied migration" not in refusal
        assert pending_migrations() == []


class DoctorCheckCurrentSchemaTest(TransactionTestCase):
    def test_doctor_check_passes_when_schema_current(self) -> None:
        assert doctor_check_self_db_migrations() is True

    def test_doctor_check_warns_but_does_not_fail_when_db_unreachable(self) -> None:
        # DB absent/offline at session start is a valid state — the doctor
        # check must WARN, not crash or block the session with a FAIL.
        buffer = io.StringIO()
        with (
            patch(
                "teatree.core.gates.schema_guard.pending_migrations",
                side_effect=OperationalError("unable to open database file"),
            ),
            redirect_stdout(buffer),
        ):
            result = doctor_check_self_db_migrations()
        assert result is True
        assert "Could not inspect self-DB migrations" in buffer.getvalue()

    def test_doctor_check_fails_on_misconfigured_connection(self) -> None:
        # A wrong alias raises ConnectionDoesNotExist (not a DatabaseError) —
        # a real misconfiguration, not a legit DB-absent state. The check
        # must fail CLOSED (FAIL/False), never report the schema current by
        # swallowing the error.
        buffer = io.StringIO()
        with (
            patch(
                "teatree.core.gates.schema_guard.pending_migrations",
                side_effect=ConnectionDoesNotExist("The connection 'bogus' doesn't exist."),
            ),
            redirect_stdout(buffer),
        ):
            result = doctor_check_self_db_migrations()
        assert result is False
        assert "FAIL" in buffer.getvalue()

    def test_doctor_check_fails_on_orm_programming_error(self) -> None:
        # A ProgrammingError (ORM regression / bad query) is a real defect,
        # not a benign DB-absent state — the check must fail CLOSED.
        buffer = io.StringIO()
        with (
            patch(
                "teatree.core.gates.schema_guard.pending_migrations",
                side_effect=ProgrammingError("relation does not exist"),
            ),
            redirect_stdout(buffer),
        ):
            result = doctor_check_self_db_migrations()
        assert result is False
        assert "FAIL" in buffer.getvalue()


# The first copy builds the worker's migrated template: tens of seconds under two throttled workers.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("django_db_setup")
@pytest.mark.parametrize(
    ("case_type", "method_name", "mutate_name"),
    [
        (
            BehindSelfDbReportingTest,
            "test_doctor_check_command_aggregates_pending_migrations",
            "_unapply_initial_migration",
        ),
        (BehindSelfDbSelfHealsTest, "test_ticket_merge_command_proceeds_past_schema_gate", "unmigrate_core"),
    ],
)
def test_an_interrupted_setup_leaves_default_on_the_worker_database(
    case_type: type[TransactionTestCase],
    method_name: str,
    mutate_name: str,
    monkeypatch: pytest.MonkeyPatch,
    django_db_blocker: DjangoDbBlocker,
) -> None:
    def interrupt() -> None:
        msg = "interrupted"
        raise RuntimeError(msg)

    worker = connection.settings_dict["NAME"]
    monkeypatch.setattr(f"{__name__}.{mutate_name}", interrupt)
    case = case_type(method_name)

    with django_db_blocker.unblock():
        with pytest.raises(RuntimeError, match="interrupted"):
            case.setUp()
        aimed_at = connection.settings_dict["NAME"]
        case.doCleanups()

    assert (aimed_at != worker, connection.settings_dict["NAME"]) == (True, worker)
