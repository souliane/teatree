"""Transient lock-failure resilience for the control-DB writes.

Under concurrent control-DB writers (the durable loop's merge ceremony running alongside fix-agents) a
transient lock failure - a ``lock_timeout`` expiry, a deadlock victim, a serialization failure - could
escape and abort the merge keystone mid-flight. ``retry_on_locked`` wraps a DB-write callable in a
bounded retry (exponential backoff, small cap) so a momentary lock blocks-then-proceeds instead of
crashing; a non-transient ``OperationalError`` and a genuinely stuck lock still surface.

The classification is pinned twice: on stubbed SQLSTATEs for every branch, and against the real
``lock_timeout`` a row held by another session raises. Only the clock (``time.sleep``) is stubbed in
the retry-control-flow tests.
"""

import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest import mock
from unittest.mock import patch

import pytest
from django.db import DatabaseError, OperationalError, ProgrammingError, connection, transaction
from django.test import TestCase, TransactionTestCase

from teatree.agents import runner
from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.modelkit import db_retry
from teatree.core.modelkit.db_retry import (
    is_connection_failure,
    is_missing_table_error,
    is_transient_lock_error,
    retry_on_locked,
    skip_when_locked,
    wait_out_locked_writes,
)
from teatree.core.models import Task, TaskAttempt, Ticket, Worktree
from teatree.core.worktree.occupancy import occupancy_holder
from teatree.db.postgres.base import ControlDatabaseUnsetError
from tests._db_failure import (
    CONNECTION_EXCEPTION,
    DEADLOCK,
    LOCK_TIMEOUT,
    LOCK_TIMEOUT_MESSAGE,
    SERIALIZATION_FAILURE,
    SERVER_SHUTTING_DOWN,
    UNDEFINED_TABLE,
    database_failure,
)
from tests._row_lock import lock_timeout_of, release_row_after, row_locked_by_another_session
from tests._scoped_sleep import sleep_recorded
from tests.factories import SessionFactory, TicketFactory, WorktreeFactory
from tests.teatree_agents._sdk_fake import fake_sdk, success_stream

_DROPPED_MESSAGE = "server closed the connection unexpectedly"


class TestClassifiers:
    @pytest.mark.parametrize("pgcode", [LOCK_TIMEOUT, DEADLOCK, SERIALIZATION_FAILURE])
    def test_a_lock_timeout_deadlock_or_serialization_failure_is_transient(self, pgcode: str) -> None:
        assert is_transient_lock_error(database_failure(pgcode)) is True

    @pytest.mark.parametrize("pgcode", [None, UNDEFINED_TABLE, SERVER_SHUTTING_DOWN])
    def test_any_other_failure_is_not_a_transient_lock(self, pgcode: str | None) -> None:
        assert is_transient_lock_error(database_failure(pgcode)) is False

    def test_a_failure_with_no_driver_cause_is_not_a_transient_lock(self) -> None:
        assert is_transient_lock_error(OperationalError(LOCK_TIMEOUT_MESSAGE)) is False

    @pytest.mark.parametrize("pgcode", [None, SERVER_SHUTTING_DOWN, CONNECTION_EXCEPTION])
    def test_an_unreachable_or_restarting_server_is_a_connection_failure(self, pgcode: str | None) -> None:
        assert is_connection_failure(database_failure(pgcode, "connection refused")) is True

    @pytest.mark.parametrize(
        "failure",
        [
            database_failure(LOCK_TIMEOUT),
            database_failure(UNDEFINED_TABLE, kind=ProgrammingError),
            ControlDatabaseUnsetError(),
        ],
        ids=["a lock timeout", "a schema error", "no control database named"],
    )
    def test_a_failure_the_server_answered_is_not_a_connection_failure(self, failure: DatabaseError) -> None:
        assert is_connection_failure(failure) is False


class TestSkipWhenLocked:
    def test_a_transient_lock_drops_the_advisory_write(self) -> None:
        with skip_when_locked("health row"):
            raise database_failure()

    def test_any_other_operational_error_surfaces(self) -> None:
        with pytest.raises(OperationalError, match="server closed"), skip_when_locked("health row"):
            raise database_failure(None, _DROPPED_MESSAGE)


class _Flaky:
    """A callable that raises a transient lock failure for the first ``n`` calls."""

    def __init__(self, fail_times: int, *, exc: Exception | None = None) -> None:
        self.fail_times = fail_times
        self.exc = exc or database_failure()
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return "ok"


class TestRetryOnLocked:
    def test_returns_value_without_retry_when_no_lock(self) -> None:
        flaky = _Flaky(fail_times=0)
        with sleep_recorded() as sleep:
            assert retry_on_locked(flaky) == "ok"
        assert flaky.calls == 1
        sleep.assert_not_called()

    def test_retries_past_a_transient_lock_and_succeeds(self) -> None:
        flaky = _Flaky(fail_times=2)
        with sleep_recorded() as sleep:
            assert retry_on_locked(flaky, attempts=5, base_delay=0.01) == "ok"
        assert flaky.calls == 3
        assert sleep.call_count == 2

    def test_backoff_is_exponential(self) -> None:
        flaky = _Flaky(fail_times=3)
        with sleep_recorded() as sleep:
            retry_on_locked(flaky, attempts=5, base_delay=0.1)
        delays = [call.args[0] for call in sleep.call_args_list]
        assert delays == [0.1, 0.2, 0.4]

    def test_stuck_lock_surfaces_after_the_cap(self) -> None:
        flaky = _Flaky(fail_times=100)
        with (
            sleep_recorded(),
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            retry_on_locked(flaky, attempts=3, base_delay=0.01)
        assert flaky.calls == 3

    def test_non_transient_operational_error_is_not_retried(self) -> None:
        flaky = _Flaky(fail_times=1, exc=database_failure(None, _DROPPED_MESSAGE))
        with (
            sleep_recorded() as sleep,
            pytest.raises(OperationalError, match="server closed"),
        ):
            retry_on_locked(flaky, attempts=5, base_delay=0.01)
        assert flaky.calls == 1
        sleep.assert_not_called()

    def test_unrelated_exception_propagates_immediately(self) -> None:
        flaky = _Flaky(fail_times=1, exc=ValueError("boom"))
        with sleep_recorded() as sleep, pytest.raises(ValueError, match="boom"):
            retry_on_locked(flaky, attempts=5, base_delay=0.01)
        assert flaky.calls == 1
        sleep.assert_not_called()


class TestRetryOnLockedInsideATransaction(TestCase):
    def test_a_lock_failure_inside_an_open_transaction_surfaces_without_a_retry(self) -> None:
        flaky = _Flaky(fail_times=1)
        with sleep_recorded() as sleep, pytest.raises(OperationalError, match="lock timeout"), transaction.atomic():
            retry_on_locked(flaky, attempts=5, base_delay=0.01)
        assert flaky.calls == 1
        sleep.assert_not_called()


class TestRetryOnLockedAgainstARealRowLock(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(lock_timeout_of(50))
        self.ticket = TicketFactory()

    def _claim_the_ticket(self) -> int:
        return Ticket.objects.filter(pk=self.ticket.pk).update(overlay="released")

    def test_a_lock_timeout_from_another_sessions_row_is_retried_until_the_row_is_free(self) -> None:
        holder = release_row_after(Ticket._meta.db_table, self.ticket.pk, seconds=0.3)

        updated = retry_on_locked(self._claim_the_ticket, attempts=8, base_delay=0.1)

        holder.join()
        assert updated == 1
        assert Ticket.objects.get(pk=self.ticket.pk).overlay == "released"

    def test_a_row_another_session_never_releases_surfaces_as_a_transient_lock(self) -> None:
        with (
            row_locked_by_another_session(Ticket._meta.db_table, self.ticket.pk),
            pytest.raises(OperationalError) as surfaced,
        ):
            retry_on_locked(self._claim_the_ticket, attempts=2, base_delay=0.01)

        assert is_transient_lock_error(surfaced.value)
        assert not is_connection_failure(surfaced.value)


class _LockedStatement:
    """An execute wrapper failing *statement* with *error* for the first *times* calls."""

    def __init__(self, error: DatabaseError | None = None, *, times: int = 1, statement: str = "SELECT 1") -> None:
        self.error = error or database_failure()
        self.times = times
        self.statement = statement
        self.calls = 0

    def __call__(self, execute: Callable[..., object], sql: str, params: object, *forwarded: object) -> object:
        if sql != self.statement:
            return execute(sql, params, *forwarded)
        self.calls += 1
        if self.calls > 100:
            msg = "the scope never gave up"
            raise AssertionError(msg)
        if self.calls <= self.times:
            raise self.error
        return execute(sql, params, *forwarded)


class TestWaitOutLockedWrites(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.multiple(db_retry, _FIRST_DELAY=0.02, _MAX_DELAY=0.05, _WAIT_BUDGET=3.0))
        self.ticket = TicketFactory()
        self.task = Task.objects.create(
            ticket=self.ticket,
            session=SessionFactory(ticket=self.ticket),
            status=Task.Status.CLAIMED,
            claimed_by="worker-A",
        )

    def _select_one(self) -> None:
        connection.cursor().execute("SELECT 1")

    def test_a_finished_run_is_recorded_once_the_lock_clears(self) -> None:
        holder = release_row_after(Task._meta.db_table, self.task.pk, seconds=0.4)

        attempt = record_result_envelope(self.task, {"summary": "finished while the row was locked"})

        holder.join()
        self.task.refresh_from_db()
        assert attempt.exit_code == 0
        assert self.task.status == Task.Status.COMPLETED
        assert TaskAttempt.objects.filter(task=self.task).count() == 1

    def test_a_dispatch_brackets_and_releases_the_task_once_the_lock_clears(self) -> None:
        checkout = Path(tempfile.mkdtemp())
        self.addCleanup(checkout.rmdir)
        worktree = WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(checkout)})
        bracketed: list[object] = []

        def drive(task: Task, **_: object) -> mock.Mock:
            bracketed.append(Task.objects.get(pk=task.pk).owner_driving_since)
            return mock.Mock(spec=TaskAttempt)

        with (
            lock_timeout_of(100),
            mock.patch.object(runner, "_run_agent", drive),
            mock.patch.object(runner, "verify_task_checkout"),
        ):
            holder = release_row_after(Task._meta.db_table, self.task.pk, seconds=0.4)
            attempt = runner.run_agent(self.task, phase="coding", overlay_skill_metadata=mock.Mock())
            holder.join()

        assert attempt is not None
        assert bracketed[0] is not None
        assert Task.objects.get(pk=self.task.pk).owner_driving_since is None
        assert occupancy_holder(Worktree.objects.get(pk=worktree.pk)) is None

    def test_a_finished_run_records_through_one_nested_lock_wait_scope(self) -> None:
        self.task.phase = "scoping"
        self.task.save(update_fields=["phase"])
        outside = len(connection.execute_wrappers)
        wrappers_at_recorder: list[int] = []

        def observe_record(
            task: Task,
            result: AgentResultBlob,
            *,
            phase: str = "",
            usage: AttemptUsage | None = None,
            envelope_parsed: bool = True,
        ) -> TaskAttempt:
            wrappers_at_recorder.append(len(connection.execute_wrappers))
            holder = release_row_after(Task._meta.db_table, task.pk, seconds=0.4)
            attempt = record_result_envelope(task, result, phase=phase, usage=usage, envelope_parsed=envelope_parsed)
            holder.join()
            return attempt

        with (
            fake_sdk(success_stream({"summary": "finished while the row was locked"})),
            mock.patch("teatree.agents.attempt_recorder.record_result_envelope", side_effect=observe_record),
        ):
            attempt = runner.run_agent(self.task, phase="scoping", overlay_skill_metadata={})

        self.task.refresh_from_db()
        assert attempt.exit_code == 0
        assert self.task.status == Task.Status.COMPLETED
        assert TaskAttempt.objects.filter(task=self.task).count() == 1
        assert wrappers_at_recorder == [outside + 1]
        assert len(connection.execute_wrappers) == outside

    def test_a_lock_error_is_retried_until_it_clears(self) -> None:
        locked = _LockedStatement(times=2)
        with wait_out_locked_writes(), connection.execute_wrapper(locked):
            self._select_one()
        assert locked.calls == 3

    def test_the_wait_doubles_up_to_its_cap(self) -> None:
        locked = _LockedStatement(times=4)
        with (
            sleep_recorded() as sleep,
            wait_out_locked_writes(),
            connection.execute_wrapper(locked),
        ):
            self._select_one()
        assert [call.args[0] for call in sleep.call_args_list] == [0.02, 0.04, 0.05, 0.05]

    def test_a_lock_error_inside_an_open_transaction_surfaces_at_once(self) -> None:
        locked = _LockedStatement()
        with (
            wait_out_locked_writes(),
            connection.execute_wrapper(locked),
            transaction.atomic(),
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            self._select_one()
        assert locked.calls == 1

    def test_a_lock_error_with_autocommit_off_surfaces_without_reissuing(self) -> None:
        locked = _LockedStatement()
        connection.set_autocommit(False)
        try:
            with (
                wait_out_locked_writes(),
                connection.execute_wrapper(locked),
                pytest.raises(OperationalError, match="lock timeout"),
            ):
                self._select_one()
        finally:
            connection.rollback()
            connection.set_autocommit(True)
        assert locked.calls == 1

    def test_any_other_operational_error_surfaces_at_once(self) -> None:
        broken = _LockedStatement(database_failure(None, _DROPPED_MESSAGE))
        with (
            wait_out_locked_writes(),
            connection.execute_wrapper(broken),
            pytest.raises(OperationalError, match="server closed"),
        ):
            self._select_one()
        assert broken.calls == 1

    def test_a_batched_statement_is_never_re_issued(self) -> None:
        batch = "UPDATE teatree_task SET id = id WHERE false"
        locked = _LockedStatement(statement=batch)
        with (
            wait_out_locked_writes(),
            connection.execute_wrapper(locked),
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            connection.cursor().executemany(batch, [()])
        assert locked.calls == 1

    def test_a_lock_that_never_clears_surfaces_within_the_budget(self) -> None:
        stuck = _LockedStatement(times=1000)
        with (
            patch.object(db_retry, "_WAIT_BUDGET", 0.2),
            wait_out_locked_writes(),
            connection.execute_wrapper(stuck),
            pytest.raises(OperationalError, match="lock timeout"),
        ):
            self._select_one()
        assert 1 < stuck.calls < 100

    def test_a_nested_scope_adds_no_second_wrapper(self) -> None:
        outside = len(connection.execute_wrappers)
        with wait_out_locked_writes():
            with wait_out_locked_writes():
                assert len(connection.execute_wrappers) == outside + 1
            assert len(connection.execute_wrappers) == outside + 1
        assert len(connection.execute_wrappers) == outside


_TABLE = "teatree_worker_generation"


class TestIsMissingTableErrorNamesTheTable:
    """Message shapes for a missing relation, fed to the table-scoped check without a database."""

    @pytest.mark.parametrize(
        "exc",
        [
            ProgrammingError(f'relation "{_TABLE}" does not exist\nLINE 1: the failing statement, on the next line'),
            ProgrammingError(f'relation "public.{_TABLE}" does not exist'),
            ProgrammingError(f"relation {_TABLE} does not exist"),
            ProgrammingError(f'(7, "relation {_TABLE} does not exist")'),
        ],
    )
    def test_the_named_relation_missing_in_any_quoting_counts(self, exc: DatabaseError) -> None:
        assert is_missing_table_error(exc, table=_TABLE) is True

    @pytest.mark.parametrize(
        "exc",
        [
            ProgrammingError('relation "teatree_other_table" does not exist'),
            ProgrammingError(f'relation "x_{_TABLE}" does not exist'),
            ProgrammingError(f'column "state" of relation "{_TABLE}" does not exist'),
            ProgrammingError(f"undefined table: {_TABLE}"),
            ProgrammingError("permission denied for table " + _TABLE),
            OperationalError(LOCK_TIMEOUT_MESSAGE),
            OperationalError("disk I/O error"),
            DatabaseError(""),
        ],
    )
    def test_any_other_database_failure_stays_adatabase_failure(self, exc: DatabaseError) -> None:
        assert is_missing_table_error(exc, table=_TABLE) is False

    def test_without_a_table_any_programming_error_is_the_schema_class(self) -> None:
        assert is_missing_table_error(ProgrammingError("syntax error at or near")) is True
        assert is_missing_table_error(OperationalError("disk I/O error")) is False
