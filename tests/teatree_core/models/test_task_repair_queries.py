from collections.abc import Callable, Sequence

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    HARNESS_REFUSED_PREFIX,
    HEAD_SUPERSEDED_PREFIX,
    LEASE_EXPIRED_PREFIX,
    NIT_HEAD_MOVED,
    PLAN_STALE_PREFIX,
    SUPERSEDED_PREFIX,
    FailureKind,
    classify_failure,
)
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_repair_queries import attempts_of_kind, repair_iterations, repair_observations
from teatree.core.models.usage_window_state import LIMIT_PARKED_PREFIX, REVIEW_HELD_PREFIX
from teatree.core.repair_loop import adjacent_work_attempts
from teatree.llm.anthropic_limits import LimitCause, LimitMatch

_CAPACITY_DIP = LimitMatch(phrase="5-hour limit", cause=LimitCause.SUBSCRIPTION_SESSION).as_reason()


def _failed(task: Task, error: str, *, fallback_from_attempt: TaskAttempt | None = None) -> TaskAttempt:
    return TaskAttempt.objects.create(
        task=task,
        error=error,
        exit_code=1,
        ended_at=timezone.now(),
        fallback_from_attempt=fallback_from_attempt,
    )


class TestRepairQueries(TestCase):
    def _phase_task(self) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_successor_outside_the_input_window_still_supersedes_its_source(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        source = TaskAttempt.objects.create(task=task, error="route refusal", exit_code=1, ended_at=timezone.now())
        TaskAttempt.objects.create(
            task=task,
            exit_code=0,
            ended_at=timezone.now(),
            fallback_from_attempt=source,
        )

        assert repair_iterations(TaskAttempt.objects.filter(pk=source.pk)) == []

    def test_only_a_work_successor_supersedes_and_audit_breaks_stall_adjacency(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        source = TaskAttempt.objects.create(task=task, error="route refusal", exit_code=1, ended_at=timezone.now())
        TaskAttempt.objects.create(
            task=task,
            error=f"{LIMIT_PARKED_PREFIX}capacity unavailable",
            exit_code=1,
            ended_at=timezone.now(),
            fallback_from_attempt=source,
        )
        TaskAttempt.objects.create(
            task=task,
            error=f"{CANCELLED_PREFIX}operator paused retry",
            exit_code=1,
            ended_at=timezone.now(),
        )
        latest = TaskAttempt.objects.create(task=task, error="route refusal", exit_code=1, ended_at=timezone.now())
        queryset = TaskAttempt.objects.filter(task__ticket=ticket)

        work = repair_iterations(queryset)
        observations = repair_observations(queryset)

        assert [attempt.pk for attempt in work] == [source.pk, latest.pk]
        assert adjacent_work_attempts(work, observations) == []

    def test_a_superseded_head_preserves_its_observation_without_spending_an_iteration(self) -> None:
        task = self._phase_task()
        first = _failed(task, "first repair")
        moved = TaskAttempt.objects.create(
            task=task,
            error=f"{HEAD_SUPERSEDED_PREFIX}the target advanced",
            exit_code=1,
            ended_at=timezone.now(),
            fallback_from_attempt=first,
            output_tokens=20,
        )
        publication = _failed(task, NIT_HEAD_MOVED, fallback_from_attempt=moved)
        second = _failed(task, "second repair")

        moved.refresh_from_db()
        assert moved.failure_kind == publication.failure_kind == FailureKind.HEAD_SUPERSEDED
        assert moved.output_tokens == 20
        assert repair_iterations(task.attempts.all()) == [first, second]
        assert [row.iteration for row in (first, moved, publication, second)] == [1, 0, 0, 2]
        assert repair_observations(task.attempts.all()) == [first, moved, publication, second]

    def test_a_review_hold_is_a_park_and_never_a_repair_iteration(self) -> None:
        task = self._phase_task()
        held = _failed(task, f"{REVIEW_HELD_PREFIX}the review waits")
        worked = _failed(task, "route refusal")
        queryset = TaskAttempt.objects.filter(task=task)

        assert list(queryset.parks()) == [held]
        assert [attempt.pk for attempt in repair_iterations(queryset)] == [worked.pk]
        assert [attempt.pk for attempt in repair_observations(queryset)] == [worked.pk]

    def test_a_capacity_dip_between_identical_failures_keeps_them_adjacent(self) -> None:
        task = self._phase_task()
        first = _failed(task, "same defect")
        dip = _failed(task, _CAPACITY_DIP)
        second = _failed(task, "same defect")
        queryset = TaskAttempt.objects.filter(task=task)

        work = repair_iterations(queryset)
        observations = repair_observations(queryset)

        assert [attempt.pk for attempt in observations] == [first.pk, second.pk]
        assert dip.pk not in {attempt.pk for attempt in work}
        assert adjacent_work_attempts(work, observations) == [first, second]

    def test_an_audit_row_between_identical_failures_breaks_adjacency_until_the_next_failure(self) -> None:
        task = self._phase_task()
        _failed(task, "same defect")
        _failed(task, f"{LEASE_EXPIRED_PREFIX}worker died")
        _failed(task, "same defect")
        queryset = TaskAttempt.objects.filter(task=task)
        assert adjacent_work_attempts(repair_iterations(queryset), repair_observations(queryset)) == []

        third = _failed(task, "same defect")

        work = repair_iterations(queryset)
        pair = adjacent_work_attempts(work, repair_observations(queryset))
        assert [attempt.pk for attempt in pair] == [work[-2].pk, third.pk]

    def test_only_a_work_successor_supersedes_its_source(self) -> None:
        for audit_or_dip in (
            f"{CANCELLED_PREFIX}operator paused retry",
            f"{SUPERSEDED_PREFIX}rework",
            f"{PLAN_STALE_PREFIX}base moved",
            f"{LEASE_EXPIRED_PREFIX}worker died",
            _CAPACITY_DIP,
        ):
            with self.subTest(successor=audit_or_dip):
                task = self._phase_task()
                source = _failed(task, "route refusal")
                _failed(task, audit_or_dip, fallback_from_attempt=source)

                assert repair_iterations(TaskAttempt.objects.filter(task=task)) == [source]

    def test_a_work_successor_supersedes_its_source(self) -> None:
        task = self._phase_task()
        source = _failed(task, "route refusal")
        successor = _failed(task, "second refusal", fallback_from_attempt=source)

        assert repair_iterations(TaskAttempt.objects.filter(task=task)) == [successor]

    def test_the_work_filter_binds_no_variable_per_attempt(self) -> None:
        attempts = 60
        task = self._phase_task()
        previous = None
        for index in range(attempts):
            previous = _failed(task, f"route refusal {index}", fallback_from_attempt=previous)
        bound: list[int] = []

        def count_parameters(
            execute: Callable[..., object], sql: str, params: Sequence[object] | None, *rest: object
        ) -> object:
            bound.append(len(params or ()))
            return execute(sql, params, *rest)

        with connection.execute_wrapper(count_parameters):
            work = repair_iterations(TaskAttempt.objects.filter(task=task))

        assert work == [previous]
        assert max(bound) < attempts


_KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"


class TestARunInterruptedFromOutsideIsNotRepairWork(TestCase):
    def _phase_task(self) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

    def test_five_killed_runs_spend_no_iteration(self) -> None:
        task = self._phase_task()
        killed = [_failed(task, _KILLED) for _ in range(5)]
        queryset = TaskAttempt.objects.filter(task=task)

        assert repair_iterations(queryset) == []
        assert {attempt.iteration for attempt in killed} == {0}

    def test_a_kill_between_two_identical_failures_keeps_them_adjacent(self) -> None:
        task = self._phase_task()
        first = _failed(task, "same defect")
        _failed(task, _KILLED)
        second = _failed(task, "same defect")
        queryset = TaskAttempt.objects.filter(task=task)

        work = repair_iterations(queryset)

        assert adjacent_work_attempts(work, repair_observations(queryset)) == [first, second]


_OUT_OF_CREDIT = LimitMatch(phrase="credit balance is too low", cause=LimitCause.API_CREDIT).as_reason()


class TestASpentCredentialIsNotRepairWork(TestCase):
    def _phase_task(self) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def test_out_of_credit_runs_spend_no_iteration_and_count_toward_no_repeated_failure(self) -> None:
        task = self._phase_task()
        for _ in range(4):
            _failed(task, _OUT_OF_CREDIT)
            _failed(task, f"{HARNESS_REFUSED_PREFIX}{_OUT_OF_CREDIT}")
        queryset = TaskAttempt.objects.filter(task=task)

        assert repair_iterations(queryset) == []
        assert repair_observations(queryset) == []
        assert attempts_of_kind(task, classify_failure(_OUT_OF_CREDIT)) == []

    def test_a_spent_credential_between_two_identical_failures_keeps_them_adjacent(self) -> None:
        task = self._phase_task()
        first = _failed(task, "same defect")
        _failed(task, _OUT_OF_CREDIT)
        second = _failed(task, "same defect")
        queryset = TaskAttempt.objects.filter(task=task)

        assert adjacent_work_attempts(repair_iterations(queryset), repair_observations(queryset)) == [first, second]


class TestAReviewOfABranchOnNoRemoteIsNotRepairWork(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

    def test_a_venue_limit_naming_only_the_missing_remote_ref_spends_no_iteration(self) -> None:
        for reason in ("the branch is not on the remote", "needs a push before any slot can grade the CI rows"):
            _failed(self.task, f"review_venue_limit: {reason}; factory/1-topic has no remote ref")

        assert repair_iterations(self.task.attempts.all()) == []
        assert repair_observations(self.task.attempts.all()) == []

    def test_a_venue_limit_with_any_other_reason_still_counts(self) -> None:
        mixed = _failed(self.task, "review_venue_limit: the branch is not on the remote; forge CI answered 401")
        other = _failed(self.task, "review_venue_limit: verify-gates hit the memory floor")

        assert repair_iterations(self.task.attempts.all()) == [mixed, other]
