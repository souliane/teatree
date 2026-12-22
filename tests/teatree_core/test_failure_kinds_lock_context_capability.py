"""Three named failure kinds, so a locked database, an exhausted context and a missing capability stop reading as crashes."""

import pytest
from claude_agent_sdk import ResultMessage
from django.utils import timezone

from teatree.agents.runner_failure_taxonomy import context_exhaustion_reason, refused_resume_reason
from teatree.core.modelkit.failure_stalls import stall_fingerprints
from teatree.core.modelkit.task_failure_taxonomy import (
    RECOVERY,
    FailureKind,
    RecoveryStrategy,
    classify_failure,
    recovery_strategy,
)
from teatree.core.models import Session, Task, TaskAttempt
from tests._merge_chain_fixtures import planned_ticket


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (
            (
                'Traceback (most recent call last):\n  File "runner.py", line 343, in _run_ready_agent\n'
                "django.db.utils.OperationalError: canceling statement due to lock timeout"
            ),
            FailureKind.DATABASE_LOCKED,
        ),
        (
            (
                'Traceback (most recent call last):\n  File "runner.py", line 343, in _run_ready_agent\n'
                "django.db.utils.OperationalError: deadlock detected"
            ),
            FailureKind.DATABASE_LOCKED,
        ),
        (
            (
                'Traceback (most recent call last):\n  File "runner.py", line 343, in _run_ready_agent\n'
                "django.db.utils.OperationalError: could not serialize access due to concurrent update"
            ),
            FailureKind.DATABASE_LOCKED,
        ),
        (
            "capability_missing: approve on example-group/tooling/example-factory: no rung; tried policy",
            FailureKind.CAPABILITY_MISSING,
        ),
        ("result_error: compaction_blocked: the transcript has no room left", FailureKind.CONTEXT_EXHAUSTED),
        ("result_error: context_exhausted at 1000000 tokens", FailureKind.CONTEXT_EXHAUSTED),
        ("result_error: the CLI exited without a result", FailureKind.RESULT_ERROR),
        (
            "result_error: context_exhausted — subtype=success — the resumed conversation ended without taking a turn",
            FailureKind.RESUME_REFUSED,
        ),
        ("Traceback (most recent call last):\nValueError: boom", FailureKind.HARNESS_CRASH),
    ],
)
def test_a_failure_text_is_named_by_its_own_kind(error: str, kind: FailureKind) -> None:
    assert classify_failure(error) == kind


@pytest.mark.parametrize(
    ("kind", "strategy"),
    [
        (FailureKind.DATABASE_LOCKED, RecoveryStrategy.RETRY),
        (FailureKind.CONTEXT_EXHAUSTED, RecoveryStrategy.RETRY),
        (FailureKind.CAPABILITY_MISSING, RecoveryStrategy.HALT),
    ],
)
def test_each_new_kind_has_its_recovery_row(kind: FailureKind, strategy: RecoveryStrategy) -> None:
    assert kind in RECOVERY
    assert recovery_strategy(kind) == strategy


def _result(*, is_error: bool, num_turns: int, result: str = "") -> ResultMessage:
    return ResultMessage(
        subtype="success" if not is_error else "error_during_execution",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=num_turns,
        session_id="s1",
        result=result or None,
    )


def test_the_runners_exhaustion_reason_is_a_context_exhaustion_not_a_refused_resume() -> None:
    reason = context_exhaustion_reason(_result(is_error=True, num_turns=40, result="Prompt is too long"))

    assert reason.startswith("result_error: context_exhausted — subtype=")
    assert classify_failure(reason) == FailureKind.CONTEXT_EXHAUSTED
    # Repeated exhaustion with the same reason is a stall the fingerprint check must see.
    assert stall_fingerprints([(FailureKind.CONTEXT_EXHAUSTED, reason), (FailureKind.CONTEXT_EXHAUSTED, reason)])


def test_the_runners_refused_resume_reason_keeps_its_own_kind() -> None:
    assert classify_failure(refused_resume_reason(_result(is_error=False, num_turns=0))) == FailureKind.RESUME_REFUSED


@pytest.mark.parametrize(
    "error",
    [
        "result_error: context_exhausted — the resumed conversation ended without taking a turn",
        "result_error: context_exhausted - the resumed conversation ended without taking a turn",
    ],
)
def test_the_older_refused_resume_spellings_stay_refused_resumes(error: str) -> None:
    assert classify_failure(error) == FailureKind.RESUME_REFUSED


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (
            "landing_unverified: no new commit — the resumed conversation ended without taking a turn",
            FailureKind.LANDING_UNVERIFIED,
        ),
        (
            "provision_failed: uv sync exited 1 — the resumed conversation ended without taking a turn",
            FailureKind.PROVISION_FAILED,
        ),
    ],
)
def test_a_reason_that_only_quotes_the_refusal_wording_keeps_its_own_kind(error: str, kind: FailureKind) -> None:
    assert classify_failure(error) == kind


class TestFailureKindsLockContextCapability:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "error",
        [
            "result_error: compaction_blocked: the transcript has no room left",
            "result_error: context_exhausted — subtype=error_during_execution — Prompt is too long",
        ],
    )
    def test_a_candidate_that_ran_out_of_context_lets_the_route_fall_back(self, error: str) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket))
        attempt = TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now(),
            exit_code=1,
            error=error,
            route_candidate_index=0,
            route_source_skill="code",
        )

        assert task.attempts.failed_route_candidates("code") == {0: attempt.pk}
