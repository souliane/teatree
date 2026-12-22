import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db.models import TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.db.models.lookups import Regex
from django.utils import timezone

from teatree.core.modelkit.db_retry import retry_on_locked
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError
from teatree.core.modelkit.task_failure_taxonomy import (
    AGENT_ABANDONED_PREFIX,
    CLAIM_MOVED_ON_MARKER,
    INTERRUPTION_SUMMARY_PREFIX,
    NOOP_OVER_COMPLETED_MARKER,
    ROW_LEFT_ALONE_SUFFIX,
    FailureKind,
)
from teatree.core.models.errors import LeaseLostError
from teatree.core.models.git_outside_the_lock import prepare_coding_exit
from teatree.core.models.task_claim import COMPLETION_FIELDS, _refuse_lost_lease, atomic_after_checkout_exit
from teatree.core.models.types import JSONObject

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt


def historical_late_interruption() -> Regex:
    summary = Coalesce(KeyTextTransform("summary", "result"), Value(""), output_field=TextField())
    prefix = re.escape(INTERRUPTION_SUMMARY_PREFIX)
    marker = re.escape(NOOP_OVER_COMPLETED_MARKER)
    claim = re.escape(CLAIM_MOVED_ON_MARKER)
    suffix = re.escape(ROW_LEFT_ALONE_SUFFIX)
    return Regex(summary, rf"(?:^(?:{prefix})?| — |[.!?] ){marker}|{claim}(?:{suffix})?$")


@dataclass(frozen=True, slots=True)
class LateAttemptFields:
    exit_code: int
    error: str
    result: JSONObject


@dataclass(frozen=True, slots=True)
class AttemptInput:
    artifact_path: str
    exit_code: int
    error: str
    result: JSONObject | None
    usage_unknown: bool
    strict_lease: bool = False


def _late_fields(
    task: "Task", *, loss: LeaseLostError, exit_code: int, error: str, result: JSONObject
) -> LateAttemptFields:
    current = retry_on_locked(
        lambda: type(task).objects.filter(pk=task.pk).values("status", "failure_kind", "failure_reason").first()
    )
    if current is not None and current["status"] == task.Status.COMPLETED:
        return LateAttemptFields(
            0,
            "",
            {
                **result,
                "summary": f"{INTERRUPTION_SUMMARY_PREFIX}{NOOP_OVER_COMPLETED_MARKER}task row already completed",
            },
        )
    if current is not None and current["failure_kind"] == FailureKind.CANCELLED:
        return LateAttemptFields(
            exit_code,
            f"{current['failure_reason']} (run interrupted: {loss})",
            {
                **result,
                "summary": f"{INTERRUPTION_SUMMARY_PREFIX}{current['failure_reason']}",
                **({"run_error": error} if error.strip() else {}),
            },
        )
    note = f"stuck_loop: {loss}"
    if error:
        note = f"{note}; run error: {error}"
    return LateAttemptFields(exit_code, note, result)


def _create_attempt(task: "Task", details: AttemptInput, *, late: bool = False) -> "TaskAttempt":
    return cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt")).objects.create(
        # no-usage: core has no provider usage payload; post-turn crashes mark usage_unknown.
        task=task,
        ended_at=timezone.now(),
        exit_code=details.exit_code,
        artifact_path=details.artifact_path,
        error=details.error,
        result=dict(details.result or {}),
        usage_unknown=details.usage_unknown,
        late_interruption=late,
    )


def settled_or_kept[R](task: "Task", details: AttemptInput, settle: Callable[[], R]) -> "R | TaskAttempt":
    """*settle*'s outcome; when an unreadable checkout leaves it unsettled, its result on a failed attempt, for a retry.

    The rolled-back completion may have released the claim on *task* in memory, so the claim it held before is put back
    for the failure's lease check: a rival's claim on the row is refused, never failed.
    """
    held = {field: getattr(task, field) for field in COMPLETION_FIELDS}
    try:
        return settle()
    except WorktreeProbeUnverifiableError as exc:
        for field, value in held.items():
            setattr(task, field, value)
        with atomic_after_checkout_exit(task):
            attempt = _create_attempt(task, replace(details, error=exc.settlement_reason))
            task.fail_claimed(reason=exc.settlement_reason)
            return attempt


def complete_unless_unsettled(task: "Task", *, result_artifact_path: str = "") -> str:
    """Complete *task*; ``""``, or why an unreadable checkout left it unsettled, kept on a failed attempt."""
    details = AttemptInput(artifact_path=result_artifact_path, exit_code=0, error="", result=None, usage_unknown=False)
    kept = settled_or_kept(task, details, lambda: task.complete(result_artifact_path=result_artifact_path))
    return kept.error if kept is not None else ""


def complete_with_attempt(task: "Task", details: AttemptInput) -> "TaskAttempt":
    try:
        retry_on_locked(lambda: _refuse_lost_lease(task))
        return retry_on_locked(lambda: _settle(task, details))
    except LeaseLostError as exc:
        if details.strict_lease:
            raise
        fields = _late_fields(
            task, loss=exc, exit_code=details.exit_code, error=details.error, result=dict(details.result or {})
        )
        late = replace(details, exit_code=fields.exit_code, error=fields.error, result=fields.result)
        return retry_on_locked(lambda: _create_attempt(task, late, late=True))


def _settle(task: "Task", details: AttemptInput) -> "TaskAttempt":
    return settled_or_kept(task, details, lambda: _settle_as_run(task, details))


def _settle_as_run(task: "Task", details: AttemptInput) -> "TaskAttempt":
    exit_code, error = details.exit_code, details.error
    reading = task.ticket.read_git_before_completing(task.phase) if exit_code == 0 else nullcontext()
    with prepare_coding_exit(task) if exit_code == 0 else nullcontext(), reading, atomic_after_checkout_exit(task):
        attempt = _create_attempt(task, details)
        if exit_code == 0:
            task.complete(result_artifact_path=details.artifact_path)
        else:
            task.fail_claimed(
                reason=error.strip() or f"{AGENT_ABANDONED_PREFIX}run exited {exit_code} with no error recorded"
            )
        return attempt


def complete_with_strict_lease(task: "Task", result: JSONObject) -> "TaskAttempt":
    return complete_with_attempt(
        task,
        AttemptInput(artifact_path="", exit_code=0, error="", result=result, usage_unknown=False, strict_lease=True),
    )
