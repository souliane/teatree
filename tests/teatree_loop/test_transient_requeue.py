"""Bounded auto-requeue of transient-FAILED tasks — the retry, hard-bounded.

A task that RETURNS a transient failure (an outage envelope, a provisioning-step
failure, an incomplete run, a coder yield that landed no commit) lands terminal
FAILED and, before this sweep, stayed there forever with no retry. The sweep
reopens it (FAILED → PENDING) so the loop resumes — but ONLY within the
repair-loop budget: a phase at its iteration cap, or stalled on two identical
failures, is NOT reopened and is escalated LOUDLY via a durable
``DeferredQuestion``. A DETERMINISTIC failure (a test failure, an assertion) is
never reopened. The hardest pin: it NEVER retries endlessly.
"""

import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from unittest import mock

import pytest
from django.db import connection
from django.db.models.signals import pre_save
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.envelope_refusal import (
    MALFORMED_RUBRIC_GRADES_PREFIX,
    NO_ENVELOPE_ERROR,
    REVIEW_CONTEXT_REFUSAL_PREFIX,
)
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.agents.result_schema_owner_stop import owner_stop_limits_lines
from teatree.config import AgentHarnessProvider
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.forge_url import directive_impl_anchor
from teatree.core.modelkit.task_failure_taxonomy import (
    CANCELLED_PREFIX,
    HALT_STAMP,
    HEAD_SUPERSEDED_PREFIX,
    PLAN_STALE_PREFIX,
    FailureKind,
)
from teatree.core.models import (
    AutoReviewDispatch,
    PullRequest,
    ReviewVerdict,
    Session,
    Task,
    TaskAttempt,
    TaskPart,
    Ticket,
    Worktree,
)
from teatree.core.models.bot_ping import BotPing
from teatree.core.models.config_setting import ConfigSetting
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.repair_loop import max_phase_iterations
from teatree.core.worktree.occupancy import WorktreeOccupiedError, acquire, occupy_ticket_checkout, task_holder_id
from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.loop.transient_requeue import _escalate_once, _non_terminal_failed_tasks, requeue_transient_failed
from teatree.loop.transient_requeue_disposal import SUPERSEDED_HEAD_STAMP
from tests._owner_channel import owner_stop
from tests._rearmed_review import PUSHED_HEAD, delivered_review, fail_review, mint_review, refused_review_at_pushed_head
from tests._refused_write import refused_write
from tests._repeat_window import before_the_repeat_window
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review

if TYPE_CHECKING:
    from contextlib import AbstractContextManager


def _failed_task(*, phase: str = "coding", state: str = Ticket.State.WORK_STARTED, issue_url: str = "") -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state, issue_url=issue_url)
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.FAILED)


def _add_failed_attempt(task: Task, *, error: str, ended_at: datetime | None = None) -> None:
    TaskAttempt.objects.create(
        task=task,
        ended_at=ended_at or timezone.now(),
        exit_code=1,
        error=error,
    )
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)


def _sibling_part(task: Task, name: str, *, status: str = Task.Status.PENDING) -> Task:
    sibling = Task.objects.create(
        ticket=task.ticket, session=task.session, phase=task.phase, status=status, owns_phase_slot=False
    )
    TaskPart.objects.create(task=sibling, ticket=task.ticket, name=name, branch=f"part-{name}", base_sha="a" * 40)
    return sibling


def _exhaustion_error(cause: LimitCause) -> str:
    """The real ``error`` string a limit-killed attempt records (``LimitMatch.as_reason``)."""
    return LimitMatch(phrase="5-hour limit", cause=cause).as_reason()


class TestTransientRequeue(TestCase):
    def test_local_eval_that_measured_nothing_is_not_requeued(self) -> None:
        task = _failed_task(phase="docs_refresh")
        _add_failed_attempt(task, error="result_error: measured nothing: 0 of 2 scenarios graded")
        assert task.attempts.latest("pk").failure_kind == FailureKind.UNCLASSIFIED

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason

    def test_transient_failed_task_is_reopened_once(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="outage_death: connection refused")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        # A second pass finds it PENDING (no longer FAILED) — no double reopen.
        assert requeue_transient_failed() == 0

    def test_repair_yields_when_an_older_active_root_owns_the_phase(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        active = Task.objects.create(ticket=ticket, session=session, phase="test")
        failed = Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.FAILED)
        _add_failed_attempt(failed, error="outage_death: connection refused")

        with self.assertNoLogs("teatree.loop.transient_requeue", level="ERROR"):
            assert requeue_transient_failed() == 0

        active.refresh_from_db()
        failed.refresh_from_db()
        assert active.status == Task.Status.PENDING
        assert failed.status == Task.Status.FAILED

        Task.objects.filter(pk=active.pk).update(status=Task.Status.COMPLETED)
        assert requeue_transient_failed() == 1
        failed.refresh_from_db()
        assert failed.status == Task.Status.PENDING

    def test_poison_row_does_not_abort_the_sweep(self) -> None:
        # One FAILED task whose processing raises an unexpected exception must NOT
        # abort the whole sweep and strand every OTHER loop's recoverable task. The poison
        # row is skipped (left FAILED, logged), the healthy row still recovers.
        poison = _failed_task()  # created first ⇒ lower pk ⇒ processed first
        _add_failed_attempt(poison, error="outage_death: poison row")
        healthy = _failed_task()
        _add_failed_attempt(healthy, error="outage_death: connection refused")

        def _raise_on_poison(error: str) -> str:
            if "poison" in error:
                msg = "classifier blew up on the poison row"
                raise ValueError(msg)
            return FailureKind.OUTAGE

        with mock.patch("teatree.loop.transient_requeue.classify_failure", side_effect=_raise_on_poison):
            reopened = requeue_transient_failed()

        healthy.refresh_from_db()
        poison.refresh_from_db()
        assert reopened == 1
        assert healthy.status == Task.Status.PENDING  # the sweep kept going past the poison row
        assert poison.status == Task.Status.FAILED  # the poison row is skipped, never fatal

    def test_empty_error_failed_task_is_escalated_not_frozen(self) -> None:
        # A FAILED task with NO recorded error matches neither the transient nor the
        # deterministic branch; without a route it froze silently — it must escalate.
        task = _failed_task()  # no attempt → empty latest error

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_halted_task_does_not_retry_or_create_a_question(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")
        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert requeue_transient_failed() == 0
        assert not DeferredQuestion.objects.exists()
        assert halted_retry_signals().signals

    def test_deterministic_failed_task_is_not_reopened(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_failed_task_on_terminal_ticket_is_not_reopened(self) -> None:
        task = _failed_task(state=Ticket.State.PR_OPENED)
        _add_failed_attempt(task, error="outage_death: connection refused")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_identical_double_failure_is_escalated_not_reopened(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_an_audit_row_between_identical_failures_breaks_stall_adjacency(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")
        _add_failed_attempt(task, error=f"{CANCELLED_PREFIX}operator paused retry")
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert not DeferredQuestion.objects.filter(answered_at__isnull=True).exists()

    def test_verbatim_identical_landing_unverified_is_escalated_not_reopened(self) -> None:
        # This caller passes no ``last_two_deterministic_kinds``, so the fingerprint check
        # is its ONLY stall check. Withholding every operator-ENVIRONMENTAL kind from it
        # would make the stall structurally unreachable here — and a coder that yields
        # without a commit twice in a row is a defect recurring, not an outage repeated.
        task = _failed_task()
        for _ in range(2):
            _add_failed_attempt(task, error="landing_unverified: coder yielded with no commit")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert "landing_unverified: coder yielded with no commit" in task.execution_reason
        assert "route" in task.execution_reason
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_verbatim_identical_outage_is_reopened_not_escalated(self) -> None:
        # The narrowing's other side: an outage says nothing about the work however often
        # its text repeats, so it stays retryable to the iteration cap.
        task = _failed_task()
        for _ in range(2):
            _add_failed_attempt(task, error="outage_death: unable to connect to api")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_refused_resume_after_park_requeues_without_a_stall_question(self) -> None:
        task = _failed_task()
        reason = (
            "result_error: context_exhausted — subtype=success — the resumed conversation ended without taking a turn"
        )
        _add_failed_attempt(task, error=reason)
        _add_failed_attempt(task, error="limit_parked: checkpoint: worker exiting")
        _add_failed_attempt(task, error=reason)

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not DeferredQuestion.objects.filter(answered_at__isnull=True).exists()

    def test_a_superseded_head_never_spends_the_remaining_transient_retry(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        cap = max_phase_iterations(task.ticket, task.phase)
        for index in range(cap - 2):
            TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, output_tokens=index)
        _add_failed_attempt(task, error=f"{HEAD_SUPERSEDED_PREFIX}the target advanced")
        _add_failed_attempt(task, error="outage_death: connection refused")

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

        _add_failed_attempt(task, error="outage_death: unable to connect to api")
        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason

    def test_budget_exhausted_is_escalated_not_reopened(self) -> None:
        cap = max_phase_iterations()
        task = _failed_task()
        # DISTINCT transient errors so no stall — the CAP is what stops it.
        for i in range(cap):
            _add_failed_attempt(task, error=f"result_error: attempt {'x' * (i + 1)} died")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_deliverable_or_directive_implementation_ticket_counts_every_healthy_turn_toward_the_cap(self) -> None:
        for issue_url in ("https://gitlab.example.com/acme/app/-/issues/7", directive_impl_anchor(5)):
            with self.subTest(issue_url=issue_url):
                task = _failed_task(issue_url=issue_url)
                for _ in range(max_phase_iterations()):
                    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0)
                _add_failed_attempt(task, error="result_error: died")

                reopened = requeue_transient_failed()

                task.refresh_from_db()
                assert (reopened, task.status) == (0, Task.Status.FAILED)

    def test_synthetic_cadence_ticket_over_cap_is_reopened_not_escalated(self) -> None:
        # architectural_review (and its cadence-scanner siblings) anchor on a synthetic
        # placeholder ticket PhaseCadence re-fires forever — a lifetime attempt count is
        # not a doom signal there the way it is for a one-shot deliverable ticket.
        cap = max_phase_iterations()
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        # Only the newest failure is inside the window, so the kind's own retry bound is not what decides.
        for i in range(cap):
            ended_at = before_the_repeat_window() if i < cap - 1 else None
            _add_failed_attempt(task, error=f"result_error: attempt {'x' * (i + 1)} died", ended_at=ended_at)

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_synthetic_review_stall_notifies_owner_once(self) -> None:
        # The cap exemption must not swallow stall detection.
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        for _ in range(2):
            _add_failed_attempt(task, error="result_error: no terminal ResultMessage")

        with self.captureOnCommitCallbacks(execute=True):
            reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").count() == 1

        notice = BotPing.objects.get(idempotency_key=f"architectural-review:failed:{task.pk}")
        assert "stalled" in notice.text
        assert "result_error: no terminal ResultMessage" in task.execution_reason
        assert 'It failed with "result_error: no terminal ResultMessage".' in notice.text
        assert "No other route is configured for this step." in notice.text

    def test_architectural_review_credit_failure_retries_on_plans(self) -> None:
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        _add_failed_attempt(task, error="api_credit: no credit")
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "[plans-only-retry]" in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        _add_failed_attempt(task, error="api_credit: still no credit")
        with self.captureOnCommitCallbacks(execute=True):
            assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").count() == 1
        assert requeue_transient_failed() == 0
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").count() == 1

    def test_architectural_review_auth_failure_retries_once_on_plans(self) -> None:
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        _add_failed_attempt(task, error="credential available: none")

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "[plans-only-retry]" in task.execution_reason
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").count() == 0

        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        _add_failed_attempt(task, error="credential available: none")
        with self.captureOnCommitCallbacks(execute=True):
            assert requeue_transient_failed() == 0
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").count() == 1

    def test_api_only_review_credit_failure_does_not_retry_on_the_same_lane(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.API_KEY.value)
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        _add_failed_attempt(task, error="api_credit: no credit")

        with self.captureOnCommitCallbacks(execute=True):
            assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert BotPing.objects.filter(idempotency_key=f"architectural-review:failed:{task.pk}").exists()

    def test_subscription_only_review_credit_failure_does_not_repeat_same_lane(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", AgentHarnessProvider.SUBSCRIPTION_OAUTH.value)
        task = _failed_task(phase="architectural_review", issue_url="architectural-review://t3-teatree")
        _add_failed_attempt(task, error="api_credit: no credit")

        with self.captureOnCommitCallbacks(execute=True):
            assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "[plans-only-retry]" not in task.execution_reason

    def test_tick_recovery_reopens_transient_failed(self) -> None:
        # The sweep is wired into the loop tick's recovery step, not just callable.
        task = _failed_task()
        _add_failed_attempt(task, error="outage_death: connection refused")

        _reap_stale_task_claims()

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_deterministic_evidence_refusal_gets_one_corrective_retry(self) -> None:
        # A coding task that landed FAILED on a missing files_modified envelope,
        # with NO committed work to salvage, gets ONE bounded corrective retry:
        # reopened PENDING with the envelope-emit instruction appended to the
        # prompt (execution_reason). A terminal FAILED on a non-terminal ticket
        # must never sit silent.
        task = _failed_task()
        _add_failed_attempt(
            task,
            error="missing required evidence for phase 'coding': result must include one of [files_modified]",
        )

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert "files_modified" in task.execution_reason
        assert "envelope" in task.execution_reason.lower()

    def test_deterministic_refusal_after_corrective_retry_is_escalated(self) -> None:
        task = _failed_task()
        _add_failed_attempt(
            task,
            error="missing required evidence for phase 'coding': result must include one of [files_modified]",
        )
        # First sweep: the corrective retry reopens it.
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

        # It fails AGAIN with a different deterministic error (no stall) — the
        # corrective retry was already spent, so it must escalate, not retry.
        _add_failed_attempt(task, error="AssertionError: still no envelope emitted")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_testing_no_envelope_refusal_gets_the_corrective_retry(self) -> None:
        # A `testing` run that emitted no JSON at all used to be recorded
        # with the RECORDER's per-field message, and `testing` is not in
        # _CORRECTIVE_PHASES — so the most literal omitted-envelope failure there
        # is never earned the retry and paged a human on the first miss. Recorded
        # honestly as the RUNNER refusal, it takes the ungated no-envelope branch
        # this function's own docstring already describes.
        task = _failed_task(phase="testing")
        _add_failed_attempt(task, error=NO_ENVELOPE_ERROR)

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert "tests_run" in task.execution_reason
        assert "envelope" in task.execution_reason.lower()

    def test_refused_owner_card_reopens_once_on_every_phase_with_the_limits(self) -> None:
        error = validate_result_keys(owner_stop("Is widget_count ready for ticket 104?") | {"summary": "x"})
        for phase in ("coding", "debugging", "testing", "planning", "shipping", "reviewing"):
            with self.subTest(phase=phase):
                task = _failed_task(
                    phase=phase, state=Ticket.State.TESTED if phase == "reviewing" else Ticket.State.WORK_STARTED
                )
                _add_failed_attempt(task, error=error)

                assert requeue_transient_failed() == 1
                task.refresh_from_db()
                assert task.status == Task.Status.PENDING
                assert "[auto-corrective-retry]" in task.execution_reason
                assert "internal shorthand" in task.execution_reason
                assert "decide it yourself" in task.execution_reason
                assert all(line in task.execution_reason for line in owner_stop_limits_lines())
                assert not DeferredQuestion.objects.exists()

    def test_review_comment_check_refusal_gets_three_revision_attempts_then_halts(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        error = "review verdict recording refused: comment check — comment lacks an exact source line"
        for _ in range(3):
            _add_failed_attempt(task, error=error)

            assert requeue_transient_failed() == 1
            task.refresh_from_db()
            assert task.status == Task.Status.PENDING
            assert "revise" in task.execution_reason.lower()
            assert not DeferredQuestion.objects.exists()

        _add_failed_attempt(task, error=error)
        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert halted_retry_signals().signals

    def test_second_refused_owner_card_halts_without_a_question(self) -> None:
        task = _failed_task(phase="planning")
        error = validate_result_keys(owner_stop("Is widget_count ready for ticket 104?") | {"summary": "x"})
        _add_failed_attempt(task, error=error)
        assert requeue_transient_failed() == 1

        _add_failed_attempt(task, error=error.replace("widget_count", "another_code_name"))

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()
        assert halted_retry_signals().signals

    def test_refused_rubric_grade_reopens_once_with_a_complete_grading_instruction(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        error = f"{MALFORMED_RUBRIC_GRADES_PREFIX}criteria 1 of ticket 2 are ungraded"
        _add_failed_attempt(task, error=error)

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "TICKET RUBRIC" in task.execution_reason
        assert "every criterion" in task.execution_reason
        assert "whole rubric_grades array" in task.execution_reason
        assert "exactly those keys corrected" not in task.execution_reason

        _add_failed_attempt(task, error=f"{MALFORMED_RUBRIC_GRADES_PREFIX}still ungraded")
        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()
        assert halted_retry_signals().signals

    def test_review_context_refusal_quoting_rubric_prefix_keeps_context_instruction(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        error = (
            f"{REVIEW_CONTEXT_REFUSAL_PREFIX}unknown keys malformed rubric_grades: — review_context takes only entries"
        )
        _add_failed_attempt(task, error=error)

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert "exactly those keys corrected" in task.execution_reason
        assert "TICKET RUBRIC" not in task.execution_reason

    def test_non_envelope_deterministic_failure_is_escalated_not_retried(self) -> None:
        # A real test failure is not an omitted-envelope class: no corrective
        # retry (the envelope note would be misleading) — escalate so it never
        # sits silent.
        task = _failed_task()
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_planning_evidence_refusal_gets_one_bounded_correction_then_halts(self) -> None:
        task = _failed_task(phase="planning")
        _add_failed_attempt(task, error="missing required evidence for phase 'planning'")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "missing required evidence for phase 'planning'" in task.execution_reason
        _add_failed_attempt(task, error="missing required evidence for phase 'planning' again")
        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_deterministic_failure_over_budget_is_escalated(self) -> None:
        cap = max_phase_iterations()
        task = _failed_task()
        for i in range(cap):
            _add_failed_attempt(task, error=f"AssertionError variant {'x' * (i + 1)}")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_deterministic_failure_on_terminal_ticket_is_left_alone(self) -> None:
        task = _failed_task(state=Ticket.State.PR_OPENED)
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_superseded_failed_task_is_retired_not_escalated(self) -> None:
        # 3366/3336/3352: a ticket whose FSM already reached a phase's output
        # (state TESTED ⇒ testing done) can still carry a stale FAILED testing task
        # from an earlier interrupted run. It must be retired silently — never
        # escalated as an away-mode question the ticket's own state already answers.
        task = _failed_task(phase="testing", state=Ticket.State.TESTED)
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.COMPLETED  # retired, not left FAILED
        assert "[superseded-retired]" in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_landed_shipping_task_is_retired_not_escalated(self) -> None:
        # 3982: the shipping task pushed its branch, opened its PR and advanced the ticket
        # to REVIEW_REQUESTED — the phase's entire purpose — then lost its lease and landed FAILED.
        # REVIEW_REQUESTED is off the linear work ladder, so has_completed_phase alone answers
        # False and the sweep escalated a repair question about work that already shipped.
        task = _failed_task(phase="shipping", state=Ticket.State.REVIEW_REQUESTED)
        _add_failed_attempt(task, error="stuck_loop: lease lost for task 1: re-claimed in-process")
        _add_failed_attempt(task, error="stuck_loop: lease lost for task 1: re-claimed in-process")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.COMPLETED
        assert "[superseded-retired]" in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_stray_pr_does_not_mask_a_deterministic_shipping_failure(self) -> None:
        # A ticket at SELF_REVIEWED can carry an OPEN pull request opened independently of
        # ship() (the no-orphan pre-push gate, the PendingPullRequest drain). A shipping
        # task that fails for a genuinely DETERMINISTIC reason on that same ticket must
        # still escalate/retry — the unrelated PR is not evidence THIS failure is moot.
        task = _failed_task(phase="shipping", state=Ticket.State.SELF_REVIEWED)
        PullRequest.objects.create(
            ticket=task.ticket,
            url="https://github.com/o/r/pull/1",
            repo="o/r",
            iid="1",
            state=PullRequest.State.OPEN,
        )
        task.fail(reason="result_error: the push gate refused the branch", by_holder=True)

        requeue_transient_failed()

        task.refresh_from_db()
        assert task.status != Task.Status.COMPLETED

    def test_a_stray_pr_is_still_trusted_for_a_genuine_lease_loss(self) -> None:
        # Reached through the sweep rather than through runner.py
        # directly: a SELF_REVIEWED ticket with an attached OPEN pull request, and THIS row's
        # own failure genuinely was a lost lease. The artifact is trusted here — the
        # asymmetry from the sibling test above is exactly the failure_kind gate.
        task = _failed_task(phase="shipping", state=Ticket.State.SELF_REVIEWED)
        PullRequest.objects.create(
            ticket=task.ticket,
            url="https://github.com/o/r/pull/2",
            repo="o/r",
            iid="2",
            state=PullRequest.State.OPEN,
        )
        task.fail(reason="stuck_loop: lease lost for task 1: re-claimed in-process", by_holder=True)

        requeue_transient_failed()

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED

    def test_live_phase_not_yet_reached_still_escalates(self) -> None:
        # Boundary guard: a FAILED task for a phase the ticket has NOT reached
        # (state TESTED, phase reviewing ⇒ produces SELF_REVIEWED, not yet reached) is a
        # genuinely blocked phase — it must still escalate, never be silently retired.
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        _add_failed_attempt(task, error="missing required evidence for phase 'reviewing'")
        _add_failed_attempt(task, error="missing required evidence for phase 'reviewing'")

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_lease_loss_with_live_successor_is_parked_not_escalated(self) -> None:
        # 3534: worker A loses its lease because a redispatch minted a fresh task B
        # for the same (ticket, phase) and B re-claimed the lease. A lands FAILED
        # carrying the `stuck_loop: lease lost … re-claimed` breach even though the
        # phase is recovering fine under B. The predecessor must park silently —
        # escalating it asks the human about a failure the system already superseded.
        # It stays FAILED (the phase never finished) and drops out of every later scan.
        predecessor = _failed_task(phase="coding")
        _add_failed_attempt(
            predecessor,
            error="stuck_loop: lease lost for task 1: re-claimed by another worker",
        )
        Task.objects.create(
            ticket=predecessor.ticket,
            session=predecessor.session,
            phase="coding",
            status=Task.Status.CLAIMED,
        )

        reopened = requeue_transient_failed()

        predecessor.refresh_from_db()
        assert reopened == 0
        assert predecessor.status == Task.Status.FAILED
        assert "[superseded-parked]" in predecessor.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0
        # The park is durable: a later sweep never resurrects it into an escalation.
        assert requeue_transient_failed() == 0
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_failed_part_is_retried_while_its_sibling_parts_are_still_pending(self) -> None:
        oldest = _failed_task(phase="coding")
        Task.objects.filter(pk=oldest.pk).update(owns_phase_slot=False)
        TaskPart.objects.create(task=oldest, ticket=oldest.ticket, name="api", branch="part-api", base_sha="a" * 40)
        _add_failed_attempt(oldest, error="outage_death: connection refused")
        siblings = [_sibling_part(oldest, "ui"), _sibling_part(oldest, "docs", status=Task.Status.CLAIMED)]

        reopened = requeue_transient_failed()

        oldest.refresh_from_db()
        assert (reopened, oldest.status) == (1, Task.Status.PENDING)
        assert "[superseded-parked]" not in oldest.execution_reason
        assert [Task.objects.get(pk=sibling.pk).status for sibling in siblings] == [
            Task.Status.PENDING,
            Task.Status.CLAIMED,
        ]

    def test_a_failed_whole_ticket_task_is_not_parked_behind_a_later_part(self) -> None:
        whole = _failed_task(phase="coding")
        _add_failed_attempt(whole, error="outage_death: connection refused")
        _sibling_part(whole, "ui")

        reopened = requeue_transient_failed()

        whole.refresh_from_db()
        assert (reopened, whole.status) == (1, Task.Status.PENDING)

    def test_failed_task_with_only_an_older_sibling_still_escalates(self) -> None:
        # Directionality guard: the newest FAILED row must NOT be retired on the
        # strength of an OLDER live sibling — only a LATER successor (higher pk)
        # supersedes it. A genuinely blocked phase whose live sibling predates it
        # is still a real halt that must escalate.
        older = _failed_task(phase="coding")
        newest = Task.objects.create(
            ticket=older.ticket,
            session=older.session,
            phase="coding",
            status=Task.Status.FAILED,
        )
        Task.objects.filter(pk=older.pk).update(status=Task.Status.CLAIMED)
        _add_failed_attempt(newest, error="deterministic failure in phase 'coding'")

        reopened = requeue_transient_failed()

        newest.refresh_from_db()
        assert reopened == 0
        assert newest.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_failed_task_with_terminal_sibling_still_escalates(self) -> None:
        # A COMPLETED/FAILED sibling is not a live successor — the phase is not being
        # worked by anyone else, so a genuine deterministic failure must still escalate.
        task = _failed_task(phase="coding")
        _add_failed_attempt(task, error="deterministic failure in phase 'coding'")
        Task.objects.create(
            ticket=task.ticket,
            session=task.session,
            phase="coding",
            status=Task.Status.COMPLETED,
        )

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_live_successor_park_leaves_the_ticket_fsm_untouched(self) -> None:
        # The park must not advance the ticket past a phase that never completed. A row
        # marked COMPLETED becomes the newest completed task for its ticket, so the
        # boot-sweep replay fires its phase transition and a PLAN_RECORDED ticket silently
        # reaches CODED while the successor is still mid-flight.
        predecessor = _failed_task(phase="coding", state=Ticket.State.PLAN_RECORDED)
        _add_failed_attempt(
            predecessor,
            error="stuck_loop: lease lost for task 1: re-claimed by another worker",
        )
        Task.objects.create(
            ticket=predecessor.ticket,
            session=predecessor.session,
            phase="coding",
            status=Task.Status.CLAIMED,
        )

        assert requeue_transient_failed() == 0
        counts = run_boot_sweeps()

        predecessor.ticket.refresh_from_db()
        assert counts.replayed_transitions == 0
        assert predecessor.ticket.state == Ticket.State.PLAN_RECORDED
        assert not predecessor.ticket.tasks.completed_in_phase("coding").exists()

    def test_live_successor_park_does_not_satisfy_the_review_completion_guard(self) -> None:
        # Same skip on the review seam: a COMPLETED park row satisfies
        # ``completed_in_phase("reviewing")`` — the guard on Ticket.review() /
        # mark_reviewed_externally() — so the replay disposes a TESTED ticket as if a
        # verdict had landed.
        predecessor = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        _add_failed_attempt(
            predecessor,
            error="stuck_loop: lease lost for task 1: re-claimed by another worker",
        )
        Task.objects.create(
            ticket=predecessor.ticket,
            session=predecessor.session,
            phase="reviewing",
            status=Task.Status.CLAIMED,
        )

        assert requeue_transient_failed() == 0
        counts = run_boot_sweeps()

        predecessor.ticket.refresh_from_db()
        assert counts.replayed_transitions == 0
        assert predecessor.ticket.state == Ticket.State.TESTED
        assert not predecessor.ticket.tasks.completed_in_phase("reviewing").exists()

    def test_churned_tasks_same_condition_collapse_to_one_health_signal(self) -> None:
        # THE FLOOD FIX: a stuck phase mints a FRESH Task row every redispatch cycle.
        # Two FAILED tasks on the same (ticket, phase) failing IDENTICALLY are ONE
        # standing condition — they must collapse to a single open DeferredQuestion,
        # not one per task (the observed 10-15x duplicate flood).
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        for _ in range(2):
            session = Session.objects.create(ticket=ticket, agent_id="review")
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.FAILED)
            _add_failed_attempt(task, error="missing required evidence for phase 'reviewing'")

        requeue_transient_failed()

        # One condition ⇒ one question, despite two distinct FAILED task rows.
        assert not DeferredQuestion.objects.exists()
        assert len(halted_retry_signals().signals) == 1

    def test_distinct_conditions_do_not_over_collapse(self) -> None:
        # Guard on the dedup: two DIFFERENT failures on the same (ticket, phase) are
        # two conditions — they must NOT collapse into one, or a real second problem
        # would be hidden behind the first.
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        errors = ("missing required evidence for phase 'reviewing'", "AssertionError: reviewer crashed")
        for error in errors:
            session = Session.objects.create(ticket=ticket, agent_id="review")
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.FAILED)
            _add_failed_attempt(task, error=error)

        requeue_transient_failed()

        assert not DeferredQuestion.objects.exists()
        assert len(halted_retry_signals().signals) == 2

    def test_bounded_never_retries_endlessly(self) -> None:
        cap = max_phase_iterations()
        task = _failed_task()
        distinct_errors = [
            "outage_death: alpha",
            "result_error: beta gone",
            "provision_failed: gamma missing",
            "landing_unverified: delta uncommitted",
            "outage_death: epsilon",
            "result_error: zeta gone",
            "provision_failed: eta missing",
        ]
        reopens = 0
        for error in distinct_errors:
            _add_failed_attempt(task, error=error)
            reopens += requeue_transient_failed()
            task.refresh_from_db()

        # Reopens are bounded by the per-phase cap — never once per tick forever.
        assert reopens == cap - 1
        assert task.status == Task.Status.FAILED

        # Escalated exactly once; re-running the sweep many more times never
        # reopens again and never spams another escalation.
        questions_after_exhaustion = DeferredQuestion.objects.filter(answered_at__isnull=True).count()
        assert questions_after_exhaustion == 0
        for _ in range(10):
            assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestTheSweepDropsAConversationNothingWillContinue(TestCase):
    """A stored agent conversation lives exactly as long as a retry of its row can still happen."""

    @staticmethod
    def _store_thread(task: Task) -> None:
        task.ticket.merge_extra(merge_into_dicts={"pydantic_ai_threads": {str(task.pk): [{"kind": "request"}]}})

    @staticmethod
    def _holds_thread(task: Task) -> bool:
        task.ticket.refresh_from_db()
        return str(task.pk) in task.ticket.extra.get("pydantic_ai_threads", {})

    def test_an_escalated_row_drops_its_conversation(self) -> None:
        task = _failed_task()
        self._store_thread(task)

        requeue_transient_failed()

        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0
        assert not self._holds_thread(task)

    def test_a_retired_row_drops_its_conversation(self) -> None:
        task = _failed_task(phase="testing", state=Ticket.State.TESTED)
        _add_failed_attempt(task, error="result_error: no terminal ResultMessage")
        self._store_thread(task)

        requeue_transient_failed()

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert not self._holds_thread(task)

    def test_a_reopened_row_keeps_its_conversation_for_the_retry(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="outage_death: connection refused")
        self._store_thread(task)

        assert requeue_transient_failed() == 1

        assert self._holds_thread(task)


class TestExhaustionAutoRequeue(TestCase):
    """Exhaustion-killed FAILED tasks auto-requeue once their window resets.

    A task that died on a subscription session/weekly or transient rate limit is a
    capacity failure, not a defect — it is
    reopened once the window HORIZON has elapsed, never escalated to a human. API-credit
    exhaustion (no timed reset) keeps the existing escalation.
    """

    def test_session_limit_task_is_reopened_after_the_window_resets(self) -> None:
        task = _failed_task()
        # The 5h session window has elapsed since the failure → capacity is back.
        _add_failed_attempt(
            task, error=_exhaustion_error(LimitCause.SUBSCRIPTION_SESSION), ended_at=timezone.now() - timedelta(hours=6)
        )

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        # No human question — a capacity dip is auto-recovered, not escalated.
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_session_limit_task_with_no_ended_at_is_reopened_not_stranded(self) -> None:
        # A limit-killed attempt can land FAILED having NEVER recorded ended_at
        # (a crash/kill after the failure classification, before the row was finalized).
        # The old ``ended is None`` guard stranded such a task forever — never past the
        # horizon, never reopened, never escalated. The horizon must anchor on started_at
        # so the task still requeues once the window has elapsed.
        task = _failed_task()
        _add_failed_attempt(task, error=_exhaustion_error(LimitCause.SUBSCRIPTION_SESSION))
        # The attempt started 6h ago (past the 5h window) and never recorded an end.
        TaskAttempt.objects.filter(task=task).update(started_at=timezone.now() - timedelta(hours=6), ended_at=None)

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        # A capacity dip auto-recovers — no human question.
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_no_ended_at_task_is_left_failed_before_the_window_resets(self) -> None:
        # The started_at fallback must still RESPECT the horizon: an attempt that started
        # only 1h ago (no ended_at) has not cleared the 5h window and must be left FAILED
        # for a later tick, not reopened prematurely.
        task = _failed_task()
        _add_failed_attempt(task, error=_exhaustion_error(LimitCause.SUBSCRIPTION_SESSION))
        TaskAttempt.objects.filter(task=task).update(started_at=timezone.now() - timedelta(hours=1), ended_at=None)

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_session_limit_task_is_left_failed_before_the_window_resets(self) -> None:
        task = _failed_task()
        # Only 1h since the failure — the 5h window has not reset yet.
        _add_failed_attempt(
            task, error=_exhaustion_error(LimitCause.SUBSCRIPTION_SESSION), ended_at=timezone.now() - timedelta(hours=1)
        )

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        # Left FAILED for a later tick — NOT escalated (it is a timed wait, not a defect).
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_api_credit_task_is_escalated_not_auto_requeued(self) -> None:
        # A $0 balance has no timed reset → it must not be auto-requeued; it stays on the
        # deterministic path and is escalated so the operator adds credits.
        task = _failed_task()
        _add_failed_attempt(
            task, error=_exhaustion_error(LimitCause.API_CREDIT), ended_at=timezone.now() - timedelta(days=30)
        )

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_repeated_session_limit_is_reopened_not_escalated_as_a_stall(self) -> None:
        # Two identical session-limit FAILED attempts in a row record two identical
        # error_fingerprints. The stall detector must NOT count usage-limit failures:
        # a capacity dip repeated across a window is auto-recovered once the horizon
        # elapses, never dead-lettered + paged to a human.
        task = _failed_task()
        err = _exhaustion_error(LimitCause.SUBSCRIPTION_SESSION)
        _add_failed_attempt(task, error=err, ended_at=timezone.now() - timedelta(hours=6))
        _add_failed_attempt(task, error=err, ended_at=timezone.now() - timedelta(hours=6))

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_repeated_rate_limit_is_reopened_not_escalated_as_a_stall(self) -> None:
        # Same invariant for the transient rate-limit cause (a distinct recoverable
        # window): repeated identical rate-limit failures must not trip the stall.
        task = _failed_task()
        err = LimitMatch(phrase="rate limit", cause=LimitCause.RATE_LIMIT).as_reason()
        _add_failed_attempt(task, error=err, ended_at=timezone.now() - timedelta(hours=1))
        _add_failed_attempt(task, error=err, ended_at=timezone.now() - timedelta(hours=1))

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestDeadReviewTargetRetired(TestCase):
    """A review task whose linked PR is CLOSED/MERGED is retired, not re-dispatched."""

    @staticmethod
    def _reviewer_task(*, phase: str = "reviewing") -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url="https://github.com/souliane/teatree/pull/3542",
        )
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.FAILED)

    def test_closed_pr_review_task_is_retired_not_reopened(self) -> None:
        task = self._reviewer_task()
        # A transient-classified error would otherwise reopen the task every tick.
        _add_failed_attempt(task, error="outage_death: agent stopped after confirming PR closed")

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=True):
            reopened = requeue_transient_failed()

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.COMPLETED  # retired, not re-queued
        assert task.ticket.state == Ticket.State.IGNORED  # terminal — drops from active scans
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_dead_pr_is_read_before_the_write_window(self) -> None:
        task = self._reviewer_task()
        _add_failed_attempt(task, error="outage_death: connection refused")
        baseline = len(connection.atomic_blocks)
        depths: list[int] = []

        def dead_pr(_url: str) -> bool:
            depths.append(len(connection.atomic_blocks))
            return True

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", side_effect=dead_pr):
            assert requeue_transient_failed() == 0

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert depths == [baseline]
        assert task.status == Task.Status.COMPLETED
        assert task.ticket.state == Ticket.State.IGNORED

    def test_adversarial_review_phase_is_also_retired(self) -> None:
        task = self._reviewer_task(phase="reviewing")
        _add_failed_attempt(task, error="outage_death: agent stopped after confirming PR closed")

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=True):
            reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.COMPLETED

    def test_live_pr_review_task_still_reopens(self) -> None:
        # Control: the retire path is gated on a provably-dead PR. A live/UNKNOWN PR
        # (fail-open False) must still reopen the transient failure exactly as before.
        task = self._reviewer_task()
        _add_failed_attempt(task, error="outage_death: connection refused")

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False):
            reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING

    def test_non_review_phase_is_not_pr_gated(self) -> None:
        # Control: a non-review phase never consults PR state — a dead PR must not
        # short-circuit an ordinary coding retry.
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
        _add_failed_attempt(task, error="outage_death: connection refused")

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=True) as dead:
            reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        dead.assert_not_called()


class TestLandedReviewRetired(TestCase):
    """A reviewer ticket whose verdict is recorded at the dispatch head is retired.

    The author ladder can say nothing about a REVIEWER-role ticket — it is minted at
    ``not_started`` and held there until ``review_delivered`` — so the recorded verdict is the
    only evidence the review landed. This sweep is the sibling of ``stuck_ticket_redispatch``
    and reads it through the same widened predicate; without a pin at this level, only one
    of the two consumers was covered.
    """

    _HEAD = "1f4b9c2ad0e7f61c83b25d90ac174e5f60a1b2c3"
    _LEASE_LOST = "stuck_loop: lease lost for task 1: re-claimed in-process"

    def _dispatched_review(self) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url="https://github.com/souliane/teatree/pull/4242",
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        AutoReviewDispatch.objects.create(slug="souliane/teatree", pr_id=4242, head_sha=self._HEAD, task=task)
        task.fail(reason=self._LEASE_LOST, by_holder=True)
        return task

    def test_a_verdict_at_the_dispatch_head_retires_the_lease_lost_review(self) -> None:
        task = self._dispatched_review()
        _add_failed_attempt(task, error=self._LEASE_LOST)
        _add_failed_attempt(task, error=self._LEASE_LOST)
        ReviewVerdict.record(
            pr_id=4242,
            slug="souliane/teatree",
            reviewed_sha=self._HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer-agent",
        )

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 0
        assert task.status == Task.Status.COMPLETED
        assert "[superseded-retired]" in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_without_a_verdict_the_same_review_is_escalated_not_retired(self) -> None:
        # Control: the retirement is gated on the recorded verdict, not on the phase — a
        # lost lease with nothing recorded is a review that genuinely did not land.
        task = self._dispatched_review()
        _add_failed_attempt(task, error=self._LEASE_LOST)

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False):
            requeue_transient_failed()

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "[superseded-retired]" not in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestSelfRepairInsteadOfPaging(TestCase):
    """A config breach with exactly one valid resolution corrects itself and never DMs."""

    invalid_pair = (
        "agent_harness_provider='openai_compatible' is not valid under agent_harness='claude_sdk'; "
        "valid: api_key, subscription_oauth"
    )

    def test_invalid_harness_provider_pair_is_corrected_and_the_task_reopened(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)

        reopened = requeue_transient_failed()

        task.refresh_from_db()
        assert reopened == 1
        assert task.status == Task.Status.PENDING
        assert ConfigSetting.objects.get_effective("agent_harness") == "pydantic_ai"

    def test_repair_writes_the_setting_before_publishing_the_retry(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)
        statuses: list[str] = []

        def observe_repair(instance: ConfigSetting, **_kwargs: object) -> None:
            if instance.key == "agent_harness":
                statuses.append(Task.objects.values_list("status", flat=True).get(pk=task.pk))

        pre_save.connect(observe_repair, sender=ConfigSetting)
        try:
            assert requeue_transient_failed() == 1
        finally:
            pre_save.disconnect(observe_repair, sender=ConfigSetting)

        assert statuses == [Task.Status.FAILED]

    def test_refused_config_write_leaves_the_task_failed_and_retryable(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)
        with (
            refused_write("teatree_config_setting", "INSERT OR UPDATE", when="NEW.key = 'agent_harness'"),
            self.assertLogs("teatree.loop.transient_requeue", level="ERROR"),
        ):
            assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "[self-repaired]" not in task.execution_reason

        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_occupied_phase_rolls_back_the_config_change(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        active = Task.objects.create(ticket=ticket, session=session, phase="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
        _add_failed_attempt(task, error=self.invalid_pair)

        assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "[self-repaired]" not in task.execution_reason
        assert not ConfigSetting.objects.filter(key="agent_harness").exists()

        Task.objects.filter(pk=active.pk).update(status=Task.Status.COMPLETED)
        assert requeue_transient_failed() == 1

    def test_self_repair_never_raises_a_question_to_a_human(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)

        requeue_transient_failed()

        assert DeferredQuestion.objects.count() == 0

    def test_self_repair_is_visible_on_the_task_it_unblocked(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)

        requeue_transient_failed()

        task.refresh_from_db()
        assert "[self-repaired] agent_harness=pydantic_ai" in task.execution_reason

    def test_a_recurrence_after_the_one_repair_escalates_normally(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error=self.invalid_pair)
        requeue_transient_failed()

        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        _add_failed_attempt(task, error=self.invalid_pair)
        requeue_transient_failed()

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.count() == 0

    def test_a_genuine_decision_still_pages(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")

        requeue_transient_failed()

        assert DeferredQuestion.objects.count() == 0


class TestDisposalReleasesTheWholeClaim(TestCase):
    """Every reopen/retire releases EVERY claim column, not the five it happens to name.

    A dead owner's ``owner_pid`` + ``owner_driving_since`` left on a row it no longer holds is
    read by ``owner_is_executing`` as "still executing" the moment the OS reuses that pid — so
    the next sweep withholds the reap of a row whose worker is long gone.
    """

    _NS = "pid:[4026531836]"
    _PR_ID = 4242
    _HEAD = "1f4b9c2ad0e7f61c83b25d90ac174e5f60a1b2c3"

    @classmethod
    def _review_task(cls, *, failed_with: str) -> Task:
        """A FAILED reviewer task — failed through ``fail()`` so its ``failure_kind`` is classified."""
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url=f"https://github.com/souliane/teatree/pull/{cls._PR_ID}",
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        task.fail(reason=failed_with, by_holder=True)
        return task

    @staticmethod
    def _stamp_owner(task: Task) -> None:
        Task.objects.filter(pk=task.pk).update(
            owner_pid=999999,
            owner_pid_namespace=TestDisposalReleasesTheWholeClaim._NS,
            owner_driving_since=timezone.now(),
        )

    def _assert_claim_released(self, task: Task) -> None:
        task.refresh_from_db()
        assert task.owner_pid is None
        assert task.owner_pid_namespace == ""
        assert task.owner_driving_since is None

    def test_a_transient_reopen_releases_the_owner_columns(self) -> None:
        task = _failed_task()
        _add_failed_attempt(task, error="outage_death: connection refused")
        self._stamp_owner(task)

        assert requeue_transient_failed() == 1

        self._assert_claim_released(task)

    def test_a_corrective_reopen_releases_the_owner_columns(self) -> None:
        task = _failed_task(phase="debugging")
        _add_failed_attempt(task, error=NO_ENVELOPE_ERROR)
        self._stamp_owner(task)

        assert requeue_transient_failed() == 1

        self._assert_claim_released(task)

    def test_a_self_repair_reopen_releases_the_owner_columns(self) -> None:
        task = _failed_task()
        _add_failed_attempt(
            task,
            error=(
                "agent_harness_provider='openai_compatible' is not valid under "
                "agent_harness='claude_sdk'; valid: api_key, subscription_oauth"
            ),
        )
        self._stamp_owner(task)

        assert requeue_transient_failed() == 1

        self._assert_claim_released(task)

    def test_a_dead_review_retire_releases_the_owner_columns(self) -> None:
        dead_pr = "outage_death: agent stopped after confirming PR closed"
        task = self._review_task(failed_with=dead_pr)
        _add_failed_attempt(task, error=dead_pr)
        self._stamp_owner(task)

        with mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=True):
            requeue_transient_failed()

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED
        self._assert_claim_released(task)

    def test_a_superseded_retire_releases_the_owner_columns(self) -> None:
        lease_lost = "stuck_loop: lease lost for task 1: re-claimed in-process"
        task = self._review_task(failed_with=lease_lost)
        AutoReviewDispatch.objects.create(slug="souliane/teatree", pr_id=self._PR_ID, head_sha=self._HEAD, task=task)
        _add_failed_attempt(task, error=lease_lost)
        ReviewVerdict.record(
            pr_id=self._PR_ID,
            slug="souliane/teatree",
            reviewed_sha=self._HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer-agent",
        )
        self._stamp_owner(task)

        requeue_transient_failed()

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED
        self._assert_claim_released(task)


class TestSpawnFailureEscalation(TestCase):
    """A halt whose agent never STARTED must not ask the operator about the ticket.

    An E2BIG spawn death happens before the child reads a byte of the task, so the
    ticket-adjudication question ("investigate, rework, or ignore") aims the operator at
    the one thing that cannot be the cause — while the real subject (the environment) is
    named nowhere in a forty-line SDK traceback.
    """

    _SPAWN_ERROR = (
        "agent could not be spawned: a single spawn argument is 181072 bytes, over this "
        "platform's 131072-byte per-argument limit (E2BIG). The agent never started, so no "
        "work was attempted and nothing about the ticket's content is implicated."
    )

    def test_a_spawn_failure_halts_with_its_cause_in_health(self) -> None:
        task = _failed_task(phase="testing")
        _add_failed_attempt(task, error=self._SPAWN_ERROR)

        requeue_transient_failed()

        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert "agent could not be spawned" in halted_retry_signals().signals[0].summary
        assert not DeferredQuestion.objects.exists()

    def test_a_work_failure_halts_with_its_cause_in_health(self) -> None:
        task = _failed_task(phase="testing")
        _add_failed_attempt(task, error="AssertionError: expected 3 got 4")

        requeue_transient_failed()

        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert "AssertionError" in halted_retry_signals().signals[0].summary
        assert not DeferredQuestion.objects.exists()

    def test_a_spawn_failure_is_never_reopened_for_a_doomed_retry(self) -> None:
        task = _failed_task(phase="testing")
        _add_failed_attempt(task, error=self._SPAWN_ERROR)

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_the_same_spawn_defect_on_two_tickets_files_one_question(self) -> None:
        # The systemic signature: unrelated tickets halting on one environmental cause
        # must reach the owner as ONE report, not one decision per ticket.
        for _ in range(2):
            _add_failed_attempt(_failed_task(phase="testing"), error=self._SPAWN_ERROR)

        requeue_transient_failed()

        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestTheKindDecidesTheRecovery(TestCase):
    """The router reads the one kind → strategy table, not a second text list.

    ``harness_crash`` is the evidence the ticket cites: environmental by classification and
    absent from the deleted text predicate, so such a task was dropped and its PR
    stayed unreviewed.
    """

    #: A raw traceback with no further marker — the shape ``harness_crash`` is FOR. It used
    #: to read "Control request timeout", which now names its own kind and no longer stands
    #: in for a generic crash; ``test_a_control_request_timeout_is_never_reopened`` below
    #: covers that string, so both halves keep a test rather than one silently taking the
    #: other's verdict.
    _CRASH = "Traceback (most recent call last):\n  File 'runner.py'\nException: boom"
    _CONTROL_TIMEOUT = (
        "Traceback (most recent call last):\n  File 'runner.py'\nException: Control request timeout: initialize"
    )

    def test_a_harness_crash_is_reopened(self) -> None:
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error=self._CRASH)

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_repeating_harness_crash_still_halts_loudly(self) -> None:
        """The widening stays bounded: two identical failures escalate rather than loop."""
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error=self._CRASH)
        assert requeue_transient_failed() == 1
        _add_failed_attempt(task, error=self._CRASH)

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    _KILLED = "claude_agent_sdk._errors.ProcessError: Command failed with exit code -15 (exit code: -15)"

    def test_a_run_killed_from_outside_is_reopened_without_spending_the_phase_budget(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        for _ in range(max_phase_iterations()):
            _add_failed_attempt(task, error=self._KILLED)
            assert requeue_transient_failed() == 1

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.ticket.state == Ticket.State.TESTED
        assert HALT_STAMP not in task.execution_reason

    def test_a_run_killed_on_every_retry_still_halts(self) -> None:
        task = _failed_task(phase="reviewing")
        reopened = 0
        for _ in range(20):
            _add_failed_attempt(task, error=self._KILLED)
            if not requeue_transient_failed():
                break
            reopened += 1

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert max_phase_iterations() <= reopened < 20

    def test_a_control_request_timeout_is_never_reopened(self) -> None:
        """The named sibling HALTs on the FIRST one: a retry walks into the same deadline.

        It arrives dressed as a traceback, so it used to be read as ``harness_crash`` and
        reopened, retried
        into a session-start path that could not answer any faster the second time.
        """
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error=self._CONTROL_TIMEOUT)

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_an_unusable_envelope_still_earns_its_one_correction(self) -> None:
        """``unexpected keys`` was unnamed before; naming it must not cost it the retry."""
        task = _failed_task()
        _add_failed_attempt(task, error="Agent result contains unexpected keys: bogus")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "envelope" in task.execution_reason.lower()

    def test_a_withheld_verdict_is_escalated_not_corrected(self) -> None:
        """Same kind as the row above; the sweep's own predicate is what declines the retry."""
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error="review verdict recording refused: reviewer identity is a maker role")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestARepairHaltIsInternalLikeItsSiblings(TestCase):
    """`repair-halt` joins `repair-stall` / `repair-cap` / `reoffer-budget` as INTERNAL.

    All four say the same thing — a phase has stopped being re-tried because retrying is
    not working — and three of them already record INTERNAL. The fourth DM'd the owner, so
    the one class of escalation reached them by whichever route it happened to take.
    """

    def setUp(self) -> None:
        super().setUp()
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/9", overlay="test")
        self.session = Session.objects.create(ticket=self.ticket, overlay="test", agent_id="agent-1")

    def _halted_task(self) -> Task:
        task = Task.objects.create(ticket=self.ticket, session=self.session, phase="coding", status=Task.Status.FAILED)
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="coding failed")
        return task

    def test_the_halt_is_a_health_signal_without_a_question(self) -> None:
        task = self._halted_task()
        _escalate_once(task, reason="budget exhausted")
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()
        assert "coding failed" in halted_retry_signals().signals[0].summary


_REASON = f"{HEAD_SUPERSEDED_PREFIX}souliane/teatree#4716 advanced from bf526560 to 21023d20"


def _pr_is_live() -> "AbstractContextManager[mock.MagicMock]":
    """Keep the dead-PR retirement out of the way — and every test off the real forge."""
    return mock.patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False)


class TestSupersededHeadReviewIsParkedNotPaged(TestCase):
    """A review whose PR moved on is parked, never escalated.

    Its recovery is a fresh dispatch at the new head, which the sweep arms by itself — so
    asking the owner adds nothing and costs a question per push.
    """

    _HEAD = "bf526560a1c4e7f80d329b6157ae4c02f8d1b3e9"

    def _superseded_review(self, *, claim_state: str, reason: str = _REASON) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url="https://github.com/souliane/teatree/pull/4716",
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        AutoReviewDispatch.objects.create(
            slug="souliane/teatree", pr_id=4716, head_sha=self._HEAD, task=task, state=claim_state
        )
        task.fail(reason=reason, by_holder=True)
        _add_failed_attempt(task, error=reason)
        return task

    def test_a_superseded_claim_parks_its_review_without_a_question(self) -> None:
        task = self._superseded_review(claim_state=AutoReviewDispatch.State.SUPERSEDED)

        with _pr_is_live():
            reopened = requeue_transient_failed()

        assert reopened == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_parked_review_leaves_the_scan_set_entirely(self) -> None:
        # The stamp has to be in the QUERY's exclude list, not merely re-parked each tick:
        # a FAILED set that keeps every parked review degrades tick latency linearly.
        task = self._superseded_review(claim_state=AutoReviewDispatch.State.SUPERSEDED)
        with _pr_is_live():
            requeue_transient_failed()

        assert task.pk not in {scanned.pk for scanned in _non_terminal_failed_tasks()}

    def test_a_review_that_failed_for_any_other_cause_is_escalated_as_before(self) -> None:
        # The control: only the head-moved cause is parked, so this cannot read as
        # "stop escalating failed reviews".
        self._superseded_review(claim_state=AutoReviewDispatch.State.DISPATCHED, reason="the reviewer vanished mid-run")

        with _pr_is_live():
            requeue_transient_failed()

        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_the_park_is_recorded_on_the_row_itself(self) -> None:
        task = self._superseded_review(claim_state=AutoReviewDispatch.State.SUPERSEDED)

        with _pr_is_live():
            requeue_transient_failed()

        task.refresh_from_db()
        assert SUPERSEDED_HEAD_STAMP in task.execution_reason

    def test_a_second_sweep_never_doubles_the_stamp(self) -> None:
        task = self._superseded_review(claim_state=AutoReviewDispatch.State.SUPERSEDED)

        with _pr_is_live():
            requeue_transient_failed()
            requeue_transient_failed()

        task.refresh_from_db()
        assert task.execution_reason.count(SUPERSEDED_HEAD_STAMP) == 1


class TestTheTicketPathParksAMovedHeadToo(TestCase):
    """The majority of verdict-review tasks hold no dispatch row at all.

    Keyed on the claim's state, the park fired on 24% of the population — so on the other
    76% a legitimate push still escalated a ``DeferredQuestion``, once per push.
    """

    def _moved_head_review(self, *, reason: str = _REASON) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.NOT_STARTED,
            issue_url="https://github.com/souliane/teatree/pull/4716",
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        task.fail(reason=reason, by_holder=True)
        _add_failed_attempt(task, error=reason)
        return task

    def test_a_moved_head_with_no_claim_row_is_parked_without_a_question(self) -> None:
        task = self._moved_head_review()

        with _pr_is_live():
            reopened = requeue_transient_failed()

        assert reopened == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert SUPERSEDED_HEAD_STAMP in task.execution_reason
        assert HALT_STAMP not in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_any_other_failure_with_no_claim_row_still_escalates(self) -> None:
        self._moved_head_review(reason="the reviewer vanished mid-run")

        with _pr_is_live():
            requeue_transient_failed()

        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0


class TestAStalePlanGetsItsPlanningPassWhereItIsParked(TestCase):
    _ERROR = f"{PLAN_STALE_PREFIX}Refusing to advance ticket 1 to CODED — its plan is stale on a declared seam."

    def _stale_coding_failure(self, *, state: str = Ticket.State.PLAN_RECORDED, issue_url: str = "") -> Task:
        task = _failed_task(state=state, issue_url=issue_url)
        _add_failed_attempt(task, error=self._ERROR)
        return task

    def _stale_coding_failures(self, count: int, *, issue_url: str = "") -> Task:
        task = self._stale_coding_failure(issue_url=issue_url)
        for _ in range(count - 1):
            _add_failed_attempt(task, error=self._ERROR)
        return task

    def test_the_row_is_parked_and_one_planning_pass_is_queued_even_with_an_open_pr(self) -> None:
        for open_pr in (False, True):
            with self.subTest(open_pr=open_pr):
                task = self._stale_coding_failure()
                if open_pr:
                    PullRequest.objects.create(
                        ticket=task.ticket, url=f"https://github.com/o/r/pull/{task.pk}", repo="o/r", iid=str(task.pk)
                    )

                assert requeue_transient_failed() == 0
                requeue_transient_failed()

                task.refresh_from_db()
                assert task.status == Task.Status.FAILED
                assert SUPERSEDED_HEAD_STAMP in task.execution_reason
                planning = task.ticket.tasks.get(phase="planning")
                assert planning.parent_task_id == task.pk
                assert "The plan is not current" in planning.execution_reason
                assert "stale on a declared seam" in planning.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_a_spent_coding_budget_halts_internally_instead_of_queueing_another_pass(self) -> None:
        task = self._stale_coding_failure()
        for index in range(max_phase_iterations()):
            _add_failed_attempt(task, error=f"result_error: work failure run {'x' * (index + 1)}")
        _add_failed_attempt(task, error=self._ERROR)

        requeue_transient_failed()

        assert not task.ticket.tasks.filter(phase="planning").exists()
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_repeated_plan_stale_cycles_halt_the_planning_pass(self) -> None:
        task = self._stale_coding_failure()
        for index in range(max_phase_iterations()):
            _add_failed_attempt(task, error=f"{self._ERROR} run {'x' * (index + 1)}")

        requeue_transient_failed()

        assert not task.ticket.tasks.filter(phase="planning").exists()
        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()

    @override_settings(MAX_PHASE_ITERATIONS=5)
    def test_the_stale_plan_halt_trips_at_the_cap_and_not_below_it(self) -> None:
        for stale_failures, halted in ((4, False), (5, True), (6, True)):
            with self.subTest(stale_failures=stale_failures):
                task = self._stale_coding_failures(stale_failures)

                requeue_transient_failed()

                task.refresh_from_db()
                assert task.ticket.tasks.filter(phase="planning").exists() is not halted
                assert (HALT_STAMP in task.execution_reason) is halted

    def test_a_loops_schedule_row_is_parked_with_no_planning_pass_and_no_question(self) -> None:
        task = self._stale_coding_failure(issue_url="architectural-review://t3-teatree")

        requeue_transient_failed()

        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason
        assert not task.ticket.tasks.filter(phase="planning").exists()
        assert not DeferredQuestion.objects.exists()

    def test_a_ticket_that_already_reached_coded_gets_no_planning_pass(self) -> None:
        task = self._stale_coding_failure(state=Ticket.State.CODED)

        requeue_transient_failed()

        assert not task.ticket.tasks.filter(phase="planning").exists()


class TestAnAuthorsOwnReviewOfAMovedPrIsReArmed(TestCase):
    def _moved_review(self, *, role: str, issue_url: str, with_pr_row: bool) -> Task:
        ticket = Ticket.objects.create(role=role, state=Ticket.State.TESTED, issue_url=issue_url)
        if with_pr_row:
            PullRequest.objects.create(ticket=ticket, url="https://github.com/o/r/pull/9", repo="o/r", iid="9")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="review"), phase="reviewing"
        )
        task.fail(reason=_REASON, by_holder=True)
        _add_failed_attempt(task, error=_REASON)
        return task

    def test_the_tickets_own_review_gets_one_fresh_review_and_the_row_is_parked(self) -> None:
        task = self._moved_review(
            role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/8", with_pr_row=True
        )

        with _pr_is_live():
            requeue_transient_failed()
            requeue_transient_failed()

        task.refresh_from_db()
        assert SUPERSEDED_HEAD_STAMP in task.execution_reason
        fresh = task.ticket.tasks.get(phase="reviewing", status=Task.Status.PENDING)
        assert fresh.parent_task_id == task.pk
        assert not DeferredQuestion.objects.exists()

    def test_a_reviewer_tickets_moved_head_is_only_parked_because_the_pr_sweep_re_arms_it(self) -> None:
        task = self._moved_review(
            role=Ticket.Role.REVIEWER, issue_url="https://github.com/o/r/pull/9", with_pr_row=False
        )
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.NOT_STARTED)

        with _pr_is_live():
            requeue_transient_failed()

        task.refresh_from_db()
        assert SUPERSEDED_HEAD_STAMP in task.execution_reason
        assert not task.ticket.tasks.filter(status=Task.Status.PENDING).exists()


class TestKeptThirdPartyClaimIsNotSwept(TestCase):
    """A third-party fail keeps a live holder's claim; the sweep must leave that row alone."""

    _TRANSIENT = "outage_death: connection refused"
    _LANDED = "result_error: no terminal ResultMessage"

    def _kept_claim_task(self, *, error: str, phase: str = "coding", state: str = Ticket.State.WORK_STARTED) -> Task:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=state)
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        task = Task.objects.create(ticket=ticket, session=session, phase=phase)
        task.claim(claimed_by="worker-1", claimed_by_session="sess-1")
        checkout = tempfile.mkdtemp()
        self.addCleanup(lambda: Path(checkout).exists() and Path(checkout).rmdir())
        worktree = Worktree.objects.create(
            ticket=ticket,
            repo_path="souliane/teatree",
            branch="feat/4872",
            state=Worktree.State.PROVISIONED,
            extra={"worktree_path": checkout},
        )
        acquire(worktree, holder=task_holder_id(task), holder_session=task.claimed_by_session)
        task.fail(reason=f"{CANCELLED_PREFIX}operator requested", by_holder=False)
        _add_failed_attempt(task, error=error)
        return task

    @staticmethod
    def _expire_lease(task: Task) -> None:
        Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))

    def _assert_left_alone(self, task: Task) -> None:
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.claimed_by == "worker-1"
        assert task.owner_pid == os.getpid()
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_transient_failure_is_not_reopened_under_a_live_holder(self) -> None:
        task = self._kept_claim_task(error=self._TRANSIENT)

        assert requeue_transient_failed() == 0

        self._assert_left_alone(task)

    def test_a_landed_phase_is_not_retired_under_a_live_holder(self) -> None:
        task = self._kept_claim_task(error=self._LANDED, phase="testing", state=Ticket.State.TESTED)

        requeue_transient_failed()

        self._assert_left_alone(task)

    def test_the_checkout_stays_refused_to_a_successor_after_the_sweep(self) -> None:
        task = self._kept_claim_task(error=self._LANDED, phase="testing", state=Ticket.State.TESTED)

        requeue_transient_failed()

        with pytest.raises(WorktreeOccupiedError), occupy_ticket_checkout(task.ticket, holder="task:999999"):
            pass

    def test_an_expired_lease_is_reopened_as_before(self) -> None:
        task = self._kept_claim_task(error=self._TRANSIENT)
        self._expire_lease(task)

        assert requeue_transient_failed() == 1

        assert Task.objects.get(pk=task.pk).status == Task.Status.PENDING

    def test_an_expired_lease_is_retired_as_before(self) -> None:
        task = self._kept_claim_task(error=self._LANDED, phase="testing", state=Ticket.State.TESTED)
        self._expire_lease(task)

        requeue_transient_failed()

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED


class TestARefusedReviewEnvelopeIsCorrectedOnceInItsOwnSession(TestCase):
    """A reviewer whose verdict envelope is refused for its SHAPE is asked once to fix it."""

    _ENVELOPE: ClassVar[dict[str, object]] = {
        "summary": "Cold review of the pull request.",
        "review_verdict": {
            "verdict": "hold",
            "reviewed_sha": "a" * 40,
            "reviewer_identity": "cold-reviewer",
            "findings": [],
        },
        "review_context": {"work_link": "https://example.test/issues/1", "documents": ["spec"], "analysis": "read"},
    }

    def _refused_review(self, task: Task | None = None) -> Task:
        if task is None:
            ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
            session = Session.objects.create(ticket=ticket, agent_id="reviewing")
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        task.claim(claimed_by="headless-reviewer")
        attempt = record_result_envelope(task, dict(self._ENVELOPE), phase="reviewing")
        assert "unknown keys work_link" in attempt.error
        return task

    def test_the_first_refusal_reopens_the_task_with_the_refused_key_named(self) -> None:
        task = self._refused_review()

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "[auto-corrective-retry]" in task.execution_reason
        assert "work_link" in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_second_refusal_escalates_instead_of_reopening(self) -> None:
        task = self._refused_review()
        assert requeue_transient_failed() == 1
        self._refused_review(Task.objects.get(pk=task.pk))

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert DeferredQuestion.objects.filter(answered_at__isnull=True).count() == 0

    def test_a_withheld_verdict_is_still_escalated_not_retried(self) -> None:
        task = _failed_task(phase="reviewing", state=Ticket.State.TESTED)
        _add_failed_attempt(task, error="missing required evidence for phase 'reviewing'")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert HALT_STAMP in task.execution_reason


class TestAFailedHoldReworkIsALiveFailure(TestCase):
    """A rework a self-review HOLD still owes is unfinished work, never a superseded dead row."""

    def _failed_rework(self, error: str) -> tuple[Ticket, Task]:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")
        with mock.patch.object(Ticket, "has_shippable_diff", return_value=True):
            Task.objects.replay_orphaned_transitions()
        rework = Task.objects.get(ticket=ticket, phase="coding", parent_task=held)
        _add_failed_attempt(rework, error=error)
        return ticket, rework

    def _both_sweeps(self) -> None:
        requeue_transient_failed()
        with mock.patch.object(Ticket, "has_shippable_diff", return_value=True):
            Task.objects.replay_orphaned_transitions()

    def _assert_still_owed(self, ticket: Ticket, rework: Task) -> None:
        ticket.refresh_from_db()
        rework.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert rework.status != Task.Status.COMPLETED
        assert not Task.objects.filter(ticket=ticket, phase="testing").exists()

    def test_a_crashed_rework_is_not_retired_and_replayed_as_finished(self) -> None:
        ticket, rework = self._failed_rework("agent crashed: exit code -9")

        self._both_sweeps()

        self._assert_still_owed(ticket, rework)

    def test_a_rework_that_returned_no_envelope_is_not_retired_and_replayed_as_finished(self) -> None:
        ticket, rework = self._failed_rework(NO_ENVELOPE_ERROR)

        self._both_sweeps()

        self._assert_still_owed(ticket, rework)


class TestMalformedEnvelopeCorrection(TestCase):
    def test_coding_parser_failure_names_the_phase_evidence(self) -> None:
        task = _failed_task(phase="coding")
        _add_failed_attempt(task, error="result is not valid JSON: Extra data at char 20")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "files_modified" in task.execution_reason

    def test_review_parser_failure_reopens_once_with_format_instruction(self) -> None:
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error="result is not valid JSON: Extra data at char 20")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "[auto-corrective-retry]" in task.execution_reason
        assert "valid JSON object" in task.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_unexpected_keys_on_same_phase_gets_the_existing_recorder_correction(self) -> None:
        task = _failed_task(phase="reviewing")
        _add_failed_attempt(task, error="Agent result contains unexpected keys: skill")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "[auto-corrective-retry]" in task.execution_reason
        assert not DeferredQuestion.objects.exists()

    def test_spent_correction_marker_still_escalates(self) -> None:
        task = _failed_task(phase="reviewing")
        task.execution_reason = "[auto-corrective-retry] prior malformed envelope"
        task.save(update_fields=["execution_reason"])
        _add_failed_attempt(task, error="result is not valid JSON: Extra data at char 20")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()


class TestAReviewOwedAfterDeliveryIsRetried(TestCase):
    """A push re-arms a delivered review, so its refused run is retried although the ticket is REVIEW_DELIVERED."""

    def test_a_refused_review_at_the_pushed_head_is_corrected_exactly_once(self) -> None:
        review = refused_review_at_pushed_head()

        assert [requeue_transient_failed(), requeue_transient_failed()] == [1, 0]

        review.refresh_from_db()
        assert review.ticket.state == Ticket.State.REVIEW_DELIVERED
        assert review.status == Task.Status.PENDING
        assert review.execution_reason.count("[auto-corrective-retry]") == 1

    def test_a_failed_review_at_the_delivered_head_is_not_retried(self) -> None:
        ticket, _ = delivered_review()
        review = fail_review(Task.objects.create(ticket=ticket, session=ticket.sessions.first(), phase="reviewing"))

        assert review.pk not in {task.pk for task in _non_terminal_failed_tasks()}
        assert requeue_transient_failed() == 0
        review.refresh_from_db()
        assert review.status == Task.Status.FAILED
        assert HALT_STAMP not in review.execution_reason

    def test_a_review_that_failed_before_the_push_is_not_revived(self) -> None:
        ticket, [earlier] = delivered_review(failures_before_delivery=1)
        mint_review(ticket, PUSHED_HEAD)

        assert earlier.pk not in {task.pk for task in _non_terminal_failed_tasks()}
