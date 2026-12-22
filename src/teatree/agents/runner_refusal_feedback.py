"""The refusal a finished turn earns, read while its session is open so the agent can fix it where it stands."""

from teatree.agents.attempt_recorder import AttemptUsage, pre_record_verdict
from teatree.agents.coordinator_answer_contract import coordinator_refusal
from teatree.agents.envelope_refusal import NO_ENVELOPE_ERROR
from teatree.agents.live_idle import RefusalFollowUp, fits_its_model_window
from teatree.agents.review_envelope_preparation import prepare_review_envelope
from teatree.agents.runner_outcomes import outcome_envelope
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.modelkit.task_failure_taxonomy import (
    FailureKind,
    RecoveryStrategy,
    classify_failure,
    is_comment_check_refusal,
    recovery_strategy,
)
from teatree.core.models import Task


def refusal_follow_up(
    task: Task, outcome: HarnessOutcome, *, phase: str, harness: str, route_candidate_index: int | None
) -> RefusalFollowUp | None:
    """The follow-up *outcome* earns from the recorder's own decision, or ``None`` when it earns none."""
    if not fits_its_model_window(outcome):
        return None
    envelope = outcome_envelope(task, outcome, phase=phase)
    error = (
        NO_ENVELOPE_ERROR
        if envelope.refused_as_prose
        else pre_record_verdict(
            task,
            envelope.result,
            phase=phase,
            usage=AttemptUsage(
                selected_harness=harness, route_candidate_index=route_candidate_index, tool_calls=outcome.tool_calls
            ),
            envelope_parsed=envelope.envelope_parsed,
        ).error
        or coordinator_refusal(envelope.result, phase or task.phase)
    )
    if not error and task.ticket.role == task.ticket.Role.REVIEWER:
        review = prepare_review_envelope(task, envelope.result.copy(), phase=phase)
        if is_comment_check_refusal(review.refusal):
            error = review.refusal
    kind = classify_failure(error) if error else ""
    if not _agent_can_fix(kind):
        return None
    repair = (
        "Revise the finding and its evidence, then return the complete result envelope again"
        if is_comment_check_refusal(error)
        else "Fix what it names in this checkout, then return the complete result envelope again"
    )
    return RefusalFollowUp(
        kind=kind,
        error=error,
        prompt=(
            f"Your result was refused before it was recorded: {error}\n"
            f"{repair} as the last thing you write, plain JSON, nothing after it."
        ),
    )


def _agent_can_fix(kind: str) -> bool:
    return kind == FailureKind.LANDING_UNVERIFIED or recovery_strategy(kind) is RecoveryStrategy.CORRECTIVE_RETRY
