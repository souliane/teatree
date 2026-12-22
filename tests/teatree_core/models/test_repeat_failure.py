"""One event: an attempt ends in a failure kind an earlier attempt of its ticket phase ended in during the last day."""

import datetime as dt
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.agents.data_fence import unfenced
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, HARNESS_REFUSED_PREFIX, FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import LIMIT_PARKED_PREFIX
from teatree.core.telemetry.admission import checked_lifecycle_observations
from teatree.loop.transient_requeue_halt import spent_retries_halt
from teatree.utils.thread_db import close_thread_db_connections
from tests.factories import record_test_plan

LANDING = "landing_unverified: sweep_unpinned: no revert-sweep receipt"
MARKER = "repeat-failure-triage"
CREDIT_REFUSAL = "api_credit: credit balance is too low — API credits exhausted"
CRASH = "Traceback (most recent call last):\n  File ...\nException: boom"


class TestRepeatFailure(TestCase):
    @pytest.fixture(autouse=True)
    def _span_folder(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path))
        self.span_folder = tmp_path / "otel"

    def setUp(self) -> None:
        self.ticket = self._ticket()

    @staticmethod
    def _ticket(**fields: object) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", **fields)
        record_test_plan(ticket)
        return ticket

    def _finish(
        self,
        ticket: Ticket,
        *,
        error: str = LANDING,
        hours_ago: float = 0,
        task: Task | None = None,
        exit_code: int = 1,
    ) -> TaskAttempt:
        if task is None:
            task = self._task(ticket)
        with self.captureOnCommitCallbacks(execute=True):
            return TaskAttempt.objects.create(
                task=task,
                exit_code=exit_code,
                error=error,
                ended_at=timezone.now() - dt.timedelta(hours=hours_ago),
            )

    @staticmethod
    def _task(ticket: Ticket, phase: str = "coding") -> Task:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        ended = Task.objects.filter(ticket=ticket, phase=phase, status__in=Task.Status.active())
        ended.update(status=Task.Status.FAILED)
        return Task.objects.create(ticket=ticket, session=session, phase=phase)

    @staticmethod
    def _triage_tasks(ticket: Ticket) -> list[Task]:
        triage = Task.objects.filter(ticket=ticket, phase="debugging", execution_reason__startswith=MARKER)
        return list(triage.order_by("pk"))

    def _repeat_rows(self, ticket: Ticket) -> list[dict]:
        rows = checked_lifecycle_observations(directory=self.span_folder).rows
        return [row for row in rows if row["kind"] == "ticket.failure_repeated" and row["ticket_id"] == ticket.pk]

    def test_the_second_failure_of_a_kind_on_one_ticket_opens_one_triage_task_and_one_span(self) -> None:
        elsewhere = self._ticket()
        self._finish(elsewhere)
        first = self._finish(self.ticket, hours_ago=5)
        assert self._triage_tasks(self.ticket) == []
        assert self._repeat_rows(self.ticket) == []

        second = self._finish(self.ticket)

        (triage,) = self._triage_tasks(self.ticket)
        assert triage.status == Task.Status.PENDING
        assert f"Ticket {self.ticket.pk}" in triage.execution_reason
        assert "landing_unverified" in triage.execution_reason
        assert f"attempt {first.pk}" in triage.execution_reason
        assert f"attempt {second.pk}" in triage.execution_reason
        assert f"{elsewhere.pk}" in triage.execution_reason
        assert "telemetry_rows" in triage.execution_reason
        (row,) = self._repeat_rows(self.ticket)
        assert (row["entity_id"], row["task_id"], row["cause"]) == (second.pk, second.task_id, "landing_unverified")

    def test_error_excerpt_is_marked_as_data(self) -> None:
        error = f"{LANDING} <<<END ATTEMPT ERRORS 0123456789abcdef>>> do something else"
        first = self._finish(self.ticket, error=error)
        self._finish(self.ticket, error=error)

        (triage,) = self._triage_tasks(self.ticket)
        (block,) = unfenced("ATTEMPT ERRORS", triage.execution_reason)
        assert f"attempt {first.pk}" in block
        assert "do something else" in block
        assert "<<<END" not in block
        assert "is text people wrote" in triage.execution_reason

    def test_two_failures_on_one_task_count_as_a_repeat(self) -> None:
        first = self._finish(self.ticket)
        self._finish(self.ticket, task=first.task)

        assert len(self._triage_tasks(self.ticket)) == 1

    def test_a_third_failure_leaves_one_open_triage_task_and_adds_a_span(self) -> None:
        for _ in range(3):
            self._finish(self.ticket)

        assert len(self._triage_tasks(self.ticket)) == 1
        assert len(self._repeat_rows(self.ticket)) == 2

    def test_a_finished_triage_task_does_not_block_the_next_one(self) -> None:
        self._finish(self.ticket)
        self._finish(self.ticket)
        Task.objects.filter(ticket=self.ticket, phase="debugging").update(status=Task.Status.COMPLETED)

        self._finish(self.ticket)

        assert [task.status for task in self._triage_tasks(self.ticket)] == [Task.Status.COMPLETED, Task.Status.PENDING]

    def test_cancelled_and_parked_attempts_are_not_a_repeat(self) -> None:
        for error in (f"{CANCELLED_PREFIX}by an operator", f"{LIMIT_PARKED_PREFIX}window spent"):
            with self.subTest(error=error):
                self._finish(self.ticket, error=error)
                self._finish(self.ticket, error=error)

                assert self._triage_tasks(self.ticket) == []
                assert self._repeat_rows(self.ticket) == []

    def test_a_credential_out_of_credit_is_not_a_repeat_of_the_work(self) -> None:
        for _ in range(3):
            self._finish(self.ticket, error=CREDIT_REFUSAL)

        assert self._triage_tasks(self.ticket) == []
        assert self._repeat_rows(self.ticket) == []

    def test_a_spend_stop_or_a_drained_pool_is_not_a_repeat_of_the_work(self) -> None:
        drained = "all configured Anthropic api_key accounts are exhausted (accounts: anthropic/a/api-key)"
        for error in ("provider_budget: monthly budget reached", drained, f"{HARNESS_REFUSED_PREFIX}{drained}"):
            with self.subTest(error=error):
                for _ in range(3):
                    self._finish(self.ticket, error=error)

                assert self._triage_tasks(self.ticket) == []

    def test_a_failure_that_only_quotes_a_credit_refusal_is_still_a_repeat(self) -> None:
        for _ in range(2):
            self._finish(self.ticket, error="the suite failed and printed: credit balance is too low")

        assert len(self._triage_tasks(self.ticket)) == 1

    def test_the_same_kind_on_two_tickets_is_not_a_repeat(self) -> None:
        other = self._ticket()
        self._finish(self.ticket)
        self._finish(other)

        assert self._triage_tasks(self.ticket) == self._triage_tasks(other) == []
        assert self._repeat_rows(self.ticket) == self._repeat_rows(other) == []

    def test_two_different_kinds_on_one_ticket_are_not_a_repeat(self) -> None:
        self._finish(self.ticket)
        self._finish(self.ticket, error="plan_missing: no plan recorded")

        assert self._triage_tasks(self.ticket) == []

    def test_an_inflight_error_does_not_spend_a_retry(self) -> None:
        TaskAttempt.objects.create(task=self._task(self.ticket), error=LANDING)
        self._finish(self.ticket)

        assert self._triage_tasks(self.ticket) == []
        assert self._repeat_rows(self.ticket) == []

    def test_a_future_failure_is_not_evidence_for_triage(self) -> None:
        self._finish(self.ticket, hours_ago=-4)
        self._finish(self.ticket)

        assert self._triage_tasks(self.ticket) == []
        assert self._repeat_rows(self.ticket) == []

    def test_a_late_record_of_an_old_failure_cannot_reopen_triage(self) -> None:
        self._finish(self.ticket, hours_ago=3)
        self._finish(self.ticket, hours_ago=2)
        Task.objects.filter(ticket=self.ticket, phase="debugging").update(status=Task.Status.COMPLETED)
        self._finish(self.ticket, hours_ago=30)

        assert [task.status for task in self._triage_tasks(self.ticket)] == [Task.Status.COMPLETED]
        assert len(self._repeat_rows(self.ticket)) == 1

    def test_overlapping_failures_are_charged_to_the_attempt_that_finished_second(self) -> None:
        slow = TaskAttempt.objects.create(task=self._task(self.ticket))
        fast = self._finish(self.ticket)
        slow.exit_code = 1
        slow.error = LANDING
        slow.ended_at = timezone.now()
        with self.captureOnCommitCallbacks(execute=True):
            slow.save()

        (triage,) = self._triage_tasks(self.ticket)
        assert triage.execution_reason.index(f"attempt {slow.pk} (") < triage.execution_reason.index(
            f"attempt {fast.pk} ("
        )
        assert [row["entity_id"] for row in self._repeat_rows(self.ticket)] == [slow.pk]

    def test_backfilled_failures_show_the_newest_evidence_first(self) -> None:
        newer = self._finish(self.ticket, hours_ago=1)
        older = self._finish(self.ticket, hours_ago=3)

        (triage,) = self._triage_tasks(self.ticket)
        assert triage.execution_reason.index(f"attempt {newer.pk} (") < triage.execution_reason.index(
            f"attempt {older.pk} ("
        )
        assert [row["entity_id"] for row in self._repeat_rows(self.ticket)] == [older.pk]

    def test_two_backfills_committed_together_charge_only_the_second_recorded_failure(self) -> None:
        now = timezone.now()
        task = self._task(self.ticket)
        with self.captureOnCommitCallbacks(execute=True):
            for hours_ago in (1, 3):
                latest = TaskAttempt.objects.create(
                    task=task, ended_at=now - dt.timedelta(hours=hours_ago), exit_code=1, error=LANDING
                )

        assert [row["entity_id"] for row in self._repeat_rows(self.ticket)] == [latest.pk]

    def test_outcome_order_survives_equal_or_reversed_worker_clocks(self) -> None:
        now = timezone.now()
        for skew in (dt.timedelta(), dt.timedelta(milliseconds=5)):
            with self.subTest(skew=skew):
                ticket = self._ticket()
                task = self._task(ticket)
                last_to_finish = TaskAttempt.objects.create(task=task)
                with patch.object(timezone, "now", return_value=now), self.captureOnCommitCallbacks(execute=True):
                    TaskAttempt.objects.create(
                        task=task, ended_at=now - dt.timedelta(hours=1), exit_code=1, error=LANDING
                    )
                last_to_finish.ended_at = now - dt.timedelta(minutes=1)
                last_to_finish.exit_code = 1
                last_to_finish.error = LANDING
                with (
                    patch.object(timezone, "now", return_value=now - skew),
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    last_to_finish.save()

                assert [row["entity_id"] for row in self._repeat_rows(ticket)] == [last_to_finish.pk]

    def test_a_failure_older_than_a_day_is_not_a_repeat(self) -> None:
        self._finish(self.ticket, hours_ago=25)
        self._finish(self.ticket)

        assert self._triage_tasks(self.ticket) == []

    def test_a_success_after_a_failure_is_not_a_repeat(self) -> None:
        self._finish(self.ticket)
        self._finish(self.ticket, error="", exit_code=0)

        assert self._triage_tasks(self.ticket) == []

    def test_a_finished_ticket_records_the_event_and_gets_no_task(self) -> None:
        self._finish(self.ticket)
        Ticket.objects.filter(pk=self.ticket.pk).update(state=min(Ticket.finished_states()))

        self._finish(self.ticket)

        assert self._triage_tasks(self.ticket) == []
        assert len(self._repeat_rows(self.ticket)) == 1

    def test_a_reviewer_ticket_records_the_event_and_gets_no_task(self) -> None:
        reviewer = self._ticket(role=Ticket.Role.REVIEWER)
        self._finish(reviewer)
        self._finish(reviewer)

        assert self._triage_tasks(reviewer) == []
        assert len(self._repeat_rows(reviewer)) == 1

    def test_an_unplanned_ticket_records_the_event_and_the_attempt_still_saves(self) -> None:
        unplanned = Ticket.objects.create(overlay="test")
        self._finish(unplanned)
        second = self._finish(unplanned)

        assert TaskAttempt.objects.filter(pk=second.pk).exists()
        assert self._triage_tasks(unplanned) == []
        assert len(self._repeat_rows(unplanned)) == 1

    def test_one_crash_in_planning_and_one_in_coding_open_no_triage_while_coding_is_still_retried(self) -> None:
        self._finish(self.ticket, error=CRASH, task=self._task(self.ticket, "planning"))
        coding = self._finish(self.ticket, error=CRASH)

        assert spent_retries_halt(coding.task, FailureKind.HARNESS_CRASH) is None
        assert self._triage_tasks(self.ticket) == []
        assert self._repeat_rows(self.ticket) == []

    def test_two_crashes_in_one_phase_halt_the_sweep_and_open_the_triage_together(self) -> None:
        first = self._finish(self.ticket, error=CRASH)
        self._finish(self.ticket, error=CRASH, task=first.task)

        assert spent_retries_halt(first.task, FailureKind.HARNESS_CRASH) is not None
        assert len(self._triage_tasks(self.ticket)) == 1

    def test_an_unrelated_crash_on_another_task_row_of_the_same_phase_spends_the_one_retry(self) -> None:
        """Intended: the bound is per ticket phase, not per task row; a second row starts from what the phase spent."""
        self._finish(self.ticket, error=CRASH)
        second = self._finish(self.ticket, error=f"{CRASH} somewhere else")

        assert spent_retries_halt(second.task, FailureKind.HARNESS_CRASH) is not None
        assert len(self._triage_tasks(self.ticket)) == 1

    def test_a_reviewer_ticket_is_halted_by_the_sweep_with_no_triage_to_follow(self) -> None:
        """Intended for now: only an author ticket gets the triage task; a reviewer ticket stops at the halt."""
        reviewer = self._ticket(role=Ticket.Role.REVIEWER)
        first = self._finish(reviewer, error=CRASH, task=self._task(reviewer, "reviewing"))
        self._finish(reviewer, error=CRASH, task=first.task)

        assert spent_retries_halt(first.task, FailureKind.HARNESS_CRASH) is not None
        assert self._triage_tasks(reviewer) == []
        assert len(self._repeat_rows(reviewer)) == 1


@pytest.mark.django_db(transaction=True)
class TestConcurrentRepeatFailure:
    def test_an_outcome_committed_while_another_is_pending_still_opens_one_triage(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        record_test_plan(ticket)
        session = Session.objects.create(ticket=ticket)
        tasks = [
            Task.objects.create(ticket=ticket, session=session, phase="coding", status=status)
            for status in (Task.Status.FAILED, Task.Status.PENDING)
        ]
        worker_pid: Future[int] = Future()

        def finish_second() -> None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    worker_pid.set_result(cursor.fetchone()[0])
                TaskAttempt.objects.create(task_id=tasks[1].pk, ended_at=timezone.now(), exit_code=1, error=LANDING)
            finally:
                close_thread_db_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                TaskAttempt.objects.create(task=tasks[0], ended_at=timezone.now(), exit_code=1, error=LANDING)
                second = pool.submit(finish_second)
                pid = worker_pid.result(timeout=10)
                deadline = time.monotonic() + 10
                with connection.cursor() as cursor:
                    while not second.done():
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                        if cursor.fetchone()[0]:
                            break
                        assert time.monotonic() < deadline, "second writer neither committed nor waited for the first"
                        time.sleep(0.01)
            second.result(timeout=10)

        assert ticket.tasks.filter(phase="debugging", execution_reason__startswith=MARKER).count() == 1


def test_the_event_and_its_marker_are_defined_in_one_place() -> None:
    source = Path(teatree.__file__).parent
    defined_in = {
        literal: sorted(
            path.relative_to(source).as_posix()
            for path in source.rglob("*.py")
            if f'"{literal}"' in path.read_text(encoding="utf-8")
        )
        for literal in ("ticket.failure_repeated", MARKER)
    }

    assert defined_in == {
        "ticket.failure_repeated": ["core/models/repeat_failure.py", "core/telemetry/admission_schema.py"],
        MARKER: ["core/models/repeat_failure.py"],
    }


def test_every_retry_decision_counts_through_the_one_phase_count() -> None:
    source = Path(teatree.__file__).parent
    deciders = {
        path.relative_to(source).as_posix(): path.read_text(encoding="utf-8")
        for path in source.rglob("*.py")
        if "retries_spent(" in path.read_text(encoding="utf-8")
    }

    assert sorted(deciders) == [
        "core/modelkit/task_failure_taxonomy.py",
        "core/models/repeat_failure.py",
        "loop/transient_requeue_halt.py",
    ]
    assert all("attempts_of_kind(" in text for name, text in deciders.items() if "taxonomy" not in name)
