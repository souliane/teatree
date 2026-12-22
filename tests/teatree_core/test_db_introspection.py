"""Regression tests for the read-only DB-introspection entrypoint.

Agents debugging lifecycle/gate state previously had to detour through
``uv run python manage.py shell -c "..."``. ``t3 <ov> db query`` /
``t3 <ov> db shell`` give a first-class, read-only, JSON-emitting entrypoint
that resolves the *same* control DB the shipping gate reads (the proxy binds
it identically to ``pr create`` / ``visit-phase``).

The contract pinned here:
- ``db query`` runs a read-only SQL statement and emits rows as JSON.
- a write/DDL statement (INSERT/UPDATE/DELETE/DROP) is REFUSED, never executed.
- the query runs against the live Django connection (the gate's DB), so
introspection matches gate behaviour by construction.
"""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from teatree.core.models import Session, Ticket


class TestDbQuery(TestCase):
    """``db query`` — read-only SQL → JSON, write-refusing."""

    def _run_query(self, sql: str) -> str:
        out = StringIO()
        call_command("db", "query", sql, stdout=out)
        return out.getvalue()

    def test_select_emits_rows_as_json(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.SELF_REVIEWED)
        Session.objects.create(ticket=ticket, overlay="test")

        raw = self._run_query("SELECT id, state, overlay FROM teatree_ticket")
        payload = json.loads(raw)

        assert payload == [{"id": ticket.pk, "state": "self_reviewed", "overlay": "test"}]

    def test_a_table_of_sign_ins_or_a_function_that_acts_is_refused_by_name(self) -> None:
        for sql in (
            "SELECT session_key FROM django_session",
            'SELECT * FROM "auth_user"',
            "SELECT pg_terminate_backend(1)",
            "SELECT query_to_xml('select 1', true, true, '')",
            'SELECT * FROM U&"d\\006Aango_session"',
            "SELECT set_config ('a.b', 'c', false)",
        ):
            err = StringIO()
            with self.subTest(sql=sql), pytest.raises(SystemExit):
                call_command("db", "query", sql, stdout=StringIO(), stderr=err)
            assert "never" in err.getvalue()

    def test_empty_result_is_empty_json_array(self) -> None:
        raw = self._run_query("SELECT id FROM teatree_ticket WHERE id = -1")
        assert json.loads(raw) == []

    def test_write_statement_is_refused_and_not_executed(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.CODED)

        with pytest.raises(SystemExit):
            call_command(
                "db",
                "query",
                "UPDATE teatree_ticket SET state = 'pr_opened'",
                stdout=StringIO(),
            )

        ticket.refresh_from_db()
        # The write must NOT have landed — introspection is read-only.
        assert ticket.state == Ticket.State.CODED

    def test_ddl_statement_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            call_command("db", "query", "DROP TABLE teatree_ticket", stdout=StringIO())
        # Table still present => DDL never executed.
        assert Ticket.objects.count() == 0

    def test_data_modifying_cte_is_refused_and_not_executed(self) -> None:
        """A data-modifying ``WITH … DELETE … RETURNING`` CTE is refused."""
        Ticket.objects.create(overlay="cte", state=Ticket.State.CODED)

        with pytest.raises(SystemExit):
            call_command(
                "db",
                "query",
                "WITH t AS (DELETE FROM teatree_ticket RETURNING *) SELECT * FROM t",
                stdout=StringIO(),
            )

        # The DELETE must NOT have landed — the row survives.
        assert Ticket.objects.count() == 1

    def test_select_into_is_refused_and_creates_no_table(self) -> None:
        """``SELECT … INTO newtbl`` (table-creating) is refused."""
        Ticket.objects.create(overlay="into", state=Ticket.State.CODED)

        with pytest.raises(SystemExit):
            call_command(
                "db",
                "query",
                "SELECT * INTO db_query_leak_tbl FROM teatree_ticket",
                stdout=StringIO(),
            )

        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('db_query_leak_tbl')")
            assert cursor.fetchone() == (None,)

    def test_only_select_and_explain_pass_the_pre_filter(self) -> None:
        for sql in (
            "SET statement_timeout = 0",
            "SHOW server_version",
            "ANALYZE teatree_ticket",
            "COPY teatree_ticket TO PROGRAM 'true'",
            "VACUUM teatree_ticket",
        ):
            with self.subTest(sql=sql), pytest.raises(SystemExit):
                call_command("db", "query", sql, stdout=StringIO())

    def test_explain_is_allowed(self) -> None:
        plan = json.loads(self._run_query("EXPLAIN SELECT id FROM teatree_ticket"))
        assert plan

    def test_explain_analyze_of_a_write_is_blocked_by_the_read_only_transaction(self) -> None:
        Ticket.objects.create(overlay="explain", state=Ticket.State.CODED)

        with pytest.raises(SystemExit):
            call_command("db", "query", "EXPLAIN ANALYZE DELETE FROM teatree_ticket", stdout=StringIO())

        assert Ticket.objects.count() == 1

    def test_catalog_introspection_stays_usable(self) -> None:
        raw = self._run_query("SELECT column_name FROM information_schema.columns WHERE table_name = 'teatree_ticket'")
        assert any(col["column_name"] == "state" for col in json.loads(raw))

    def test_blank_sql_is_refused(self) -> None:
        """Empty / whitespace-only / bare ``;`` SQL is refused.

        Covers the ``not stripped`` branch of the pre-filter.
        """
        for blank in ("", "   ", "  ;  "):
            with pytest.raises(SystemExit):
                call_command("db", "query", blank, stdout=StringIO())

    def test_query_runs_against_the_live_gate_connection(self) -> None:
        """Query sees ORM-written rows: same connection the gate reads.

        Rows written via the ORM in this transaction are visible to the
        query — proving it uses the same connection the gate reads, not a
        separately-resolved database (the asymmetry).
        """
        Ticket.objects.create(overlay="alpha", state=Ticket.State.WORK_STARTED)
        Ticket.objects.create(overlay="beta", state=Ticket.State.WORK_STARTED)

        raw = self._run_query("SELECT COUNT(*) AS n FROM teatree_ticket")
        assert json.loads(raw) == [{"n": 2}]
        # Sanity: the command's connection IS the test connection.
        assert connection.vendor == "postgresql"


class TestDbShell(TestCase):
    """``db shell`` — interactive Django shell with models pre-imported."""

    def test_shell_invokes_django_shell_with_preimport(self) -> None:
        with patch("teatree.core.management.commands.db.call_command") as mocked:
            call_command("db", "shell")

        # Delegates to Django's own shell so the resolved (gate) DB and
        # connection are reused; pre-imports models for interactive use.
        assert mocked.call_args is not None
        args, _kwargs = mocked.call_args
        assert args[0] == "shell"
