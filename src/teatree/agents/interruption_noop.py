"""The exit-0 attempt an interruption records when it is not the verdict on the work, also over a settled row."""

import logging
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.agents.result_schema import AgentResultBlob
from teatree.core.models import NOOP_OVER_COMPLETED_MARKER, Task, TaskAttempt

if TYPE_CHECKING:
    from teatree.agents.attempt_recorder import AttemptUsage

logger = logging.getLogger(__name__)


def record_noop_over_completed_row(
    task: Task,
    *,
    interruption: str,
    produced: AgentResultBlob | None = None,
    usage: "AttemptUsage | None" = None,
) -> TaskAttempt:
    """Record the interruption of a run whose row had already COMPLETED — exit-0, no failure.

    The row's own status is left exactly as it is: this run is the one that has nothing to say
    about it. What it DID produce is kept: a reviewing agent may emit its verdict envelope and
    only then lose its lease. So *produced* rides onto the attempt, which makes the work
    durable and inspectable without re-driving an FSM the rival run owns.
    """
    logger.info("Task %s was interrupted after its row completed: %s", task.pk, interruption)
    return record_interrupted_attempt(
        task,
        summary=f"{NOOP_OVER_COMPLETED_MARKER}{interruption}",
        produced=produced,
        late=True,
        usage=usage,
    )


def record_noop_over_cancelled_row(
    task: Task, *, interruption: str, usage: "AttemptUsage | None" = None
) -> TaskAttempt:
    """Record the interruption of a run an operator had already cancelled, leaving the cancel standing.

    Re-failing the row would reclassify it ``lease_lost``, which the stuck-ticket sweep reads
    as a genuine failure and re-dispatches.
    """
    from teatree.agents.attempt_recorder import usage_fields

    logger.info("Task %s was interrupted after an operator cancelled it: %s", task.pk, interruption)
    return TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=f"{task.failure_reason} (run interrupted: {interruption})",
        result={},
        late_interruption=True,
        **usage_fields(usage),
    )


def record_interrupted_attempt(
    task: Task,
    *,
    summary: str,
    produced: AgentResultBlob | None = None,
    usage: "AttemptUsage | None" = None,
    late: bool = False,
) -> TaskAttempt:
    """The exit-0 attempt an interruption records when it is not the verdict on the work."""
    from teatree.agents.attempt_recorder import usage_fields, with_transport_records

    result: AgentResultBlob = {**(produced or {})}
    # The interruption is appended rather than substituted: both what the run produced and
    # what stopped it are load-bearing for whoever reads the attempt back.
    produced_summary = str(result.get("summary") or "").strip()
    result["summary"] = f"{produced_summary} — {summary}" if produced_summary else summary
    return TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=0,
        error="",
        late_interruption=late,
        result=with_transport_records(result, usage),
        **usage_fields(usage),
    )
