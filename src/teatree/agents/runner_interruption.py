"""What a headless run records when something INTERRUPTED it, rather than the work failing.

Split out of :mod:`teatree.agents.runner` (at its module-health LOC cap): deciding whether a
lost lease, a watchdog breach, a ceiling or a race with a rival worker is a failure, a park, a
no-op or a landed outcome is one self-contained judgement, distinct from the run/heartbeat
orchestration the runner owns. ``_record_failure`` comes with them because it is the branch every one of those
judgements can fall through to; the runner imports it back for its own pre-turn failures.
"""

import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.agents.interruption_noop import (
    record_interrupted_attempt,
    record_noop_over_cancelled_row,
    record_noop_over_completed_row,
)
from teatree.agents.operator_pause_notice import operator_pause_reason
from teatree.agents.result_schema import AgentResultBlob, check_evidence
from teatree.agents.runner_usage import DispatchProvenance, UsageObservation, _attempt_usage
from teatree.agents.usage_window import ParkOptions
from teatree.agents.usage_window import _record_locked_park as record_park
from teatree.core.claim_liveness import RELEASED_CLAIM
from teatree.core.modelkit.task_failure_taxonomy import CLAIM_MOVED_ON_MARKER, LEASE_LOSS_PARKS, ROW_LEFT_ALONE_SUFFIX
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.phase_landing import phase_landing_evidence
from teatree.core.models.task_attempt import work_started_at
from teatree.core.models.task_cancel_source import CANCELLED_ROW
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.core.models.task_repair_queries import lease_loss_parks
from teatree.core.models.usage_window_state import CHECKPOINT_PARKED_PREFIX

if TYPE_CHECKING:
    from teatree.agents.attempt_recorder import AttemptUsage
    from teatree.agents.runner_stream import HarnessOutcome

logger = logging.getLogger(__name__)

_STUCK_LOOP_PREFIX = "stuck_loop: "


@dataclass(frozen=True, slots=True)
class CeilingSalvage:
    """What a Claude-lane run needs to keep the envelope it finished before something cut it off.

    The turn ceiling, the runtime ceiling, a full context window and a blocked compaction all end
    a run that may already have written its result envelope. Only that envelope counts, recorded
    through the normal recorder against this task's own claim. The ticket's state proves nothing
    about this run, so a cut-short run with no such envelope is recorded as its failure.
    """

    phase: str
    lane: str
    provenance: DispatchProvenance
    account: str = ""

    def kept(self, task: Task, outcome: "HarnessOutcome") -> TaskAttempt | None:
        """Record the envelope a cut-short run finished; ``None`` leaves the outcome to the ordinary recording."""
        produced = _produced_result(outcome)
        if (
            outcome.paused
            or outcome.repair_failed
            or not outcome.cut_short
            or not produced
            or check_evidence(produced, self.phase)
        ):
            return None
        if Task.objects.filter(pk=task.pk, status=Task.Status.COMPLETED).exists():
            return None
        from teatree.agents.attempt_recorder import record_result_envelope

        usage = _attempt_usage(
            outcome.result_message,
            UsageObservation(
                lane=self.lane,
                reasoning_effort=self.provenance.reasoning_effort,
                skills_loaded=self.provenance.skills_loaded,
                tool_calls=outcome.tool_calls,
                provenance=self.provenance,
                context_tokens=outcome.context_tokens,
                model_fell_back=outcome.model_fell_back,
            ),
        )
        usage = replace(usage, account=self.account)
        return record_result_envelope(task, produced, phase=self.phase, usage=usage)


def _record_stuck_outcome(
    task: Task, outcome: "HarnessOutcome", *, stuck_reason: str, usage: "AttemptUsage | None" = None
) -> TaskAttempt:
    """Record an interrupted run: a no-op, a park, the LANDED outcome where its evidence exists, else the failure.

     An interruption noticed AFTER the row reached COMPLETED is a no-op, never a failure:
    the run had nothing left to hand over, and writing a failure over a finished
     row buries a real completion, inflates the environmental-failure rate and feeds the
     auto-repair sweep a "re-do this" signal for work that is done.

     A deploy CHECKPOINT parks the run to resume its conversation on the fresh worker:
     the drain interrupted it, so it is a scheduling event, never a failure or a work iteration.

     A LOST LEASE says the lease lapsed, not that the work failed: the landed outcome where the
     phase's evidence exists, else a park to resume (:func:`_record_lease_loss`). A watchdog breach
     is a genuine runaway with no such alibi, so it stays a recorded failure here, carrying the text
     the run had written; on the Claude lane :class:`CeilingSalvage` has already recorded any
     envelope such a run finished.
    """
    if Task.objects.filter(pk=task.pk, status=Task.Status.COMPLETED).exists():
        return record_noop_over_completed_row(
            task, interruption=stuck_reason, produced=_produced_result(outcome), usage=usage
        )
    cancelled = Task.objects.filter(CANCELLED_ROW, pk=task.pk).first()
    if cancelled is not None:
        return record_noop_over_cancelled_row(cancelled, interruption=stuck_reason, usage=usage)
    if outcome.paused:
        return _record_operator_pause(task, usage=usage, by=outcome.paused_by)
    if outcome.checkpointed:
        summary = outcome.unfinished_result.get("summary", "")
        return _record_checkpoint(task, checkpoint=stuck_reason, usage=usage, summary=summary)
    if outcome.lease_lost:
        return _record_lease_loss(task, outcome, lease_loss=stuck_reason, usage=usage)
    return _record_failure(
        task, error=f"{_STUCK_LOOP_PREFIX}{stuck_reason}", result=outcome.unfinished_result, usage=usage
    )


def _left_alone(
    task: Task, *, interruption: str, usage: "AttemptUsage | None", produced: AgentResultBlob | None = None
) -> TaskAttempt:
    logger.warning("Task %s: %s after its claim moved on; leaving the row alone", task.pk, interruption)
    return record_interrupted_attempt(
        task,
        summary=f"{interruption}{CLAIM_MOVED_ON_MARKER}{ROW_LEFT_ALONE_SUFFIX}",
        produced=produced,
        late=True,
        usage=usage,
    )


def _record_operator_pause(task: Task, *, usage: "AttemptUsage | None", by: str = "") -> TaskAttempt:
    with transaction.atomic():
        if locked_run_task(task) is not None:
            return record_park(
                task,
                reason=operator_pause_reason(by),
                not_before=timezone.now() + timedelta(days=3650),
                usage=usage,
            )
    return _left_alone(task, interruption="operator pause", usage=usage)


def _record_checkpoint(
    task: Task,
    *,
    checkpoint: str,
    usage: "AttemptUsage | None",
    summary: str = "",
    prefix: str = CHECKPOINT_PARKED_PREFIX,
) -> TaskAttempt:
    """Park the run to resume it — unless a rival now holds its claim, when the row is no longer its to park."""
    with transaction.atomic():
        if locked_run_task(task) is not None:
            return record_park(
                task,
                reason=f"{prefix}{checkpoint}",
                not_before=timezone.now(),
                usage=usage,
                options=ParkOptions(summary=summary, provider_refused=False),
            )
    return _left_alone(task, interruption=checkpoint, usage=usage, produced={"summary": summary} if summary else None)


def _record_lease_loss(
    task: Task, outcome: "HarnessOutcome", *, lease_loss: str, usage: "AttemptUsage | None"
) -> TaskAttempt:
    """Land the phase its evidence proves, else park the run to resume while its row is its own or nobody's.

    The run fails once its parks are spent. A row a new owner claimed, or that something else parked or
    ended, is never written: only the attempt is.
    """
    summary = outcome.unfinished_result.get("summary", "")
    with transaction.atomic():
        live = locked_run_task(task, or_due=True)
        current = live or Task.objects.select_related("ticket").get(pk=task.pk)
        evidence = phase_landing_evidence(current, trust_phase_artifact=True)
        if live is None:
            detail = f"{lease_loss} — {evidence}" if evidence else lease_loss
            produced = {"summary": summary} if summary else None
            return _left_alone(task, interruption=detail, usage=usage, produced=produced)
        if evidence:
            return _record_landed(live, evidence=evidence, lease_loss=lease_loss, usage=usage)
        if outcome.thread:
            from teatree.agents.pydantic_ai_resume import persist_parked_thread

            persist_parked_thread(live, outcome.thread)
        if lease_loss_parks(live) < LEASE_LOSS_PARKS:
            return record_park(
                live,
                reason=f"{CHECKPOINT_PARKED_PREFIX}{lease_loss}",
                not_before=timezone.now(),
                usage=usage,
                options=ParkOptions(summary=summary, provider_refused=False),
            )
        attempt = _failed_attempt(
            live, error=f"{_STUCK_LOOP_PREFIX}{lease_loss}", result=outcome.unfinished_result, usage=usage
        )
        if live.status == Task.Status.CLAIMED:
            live.fail_claimed(reason=attempt.error)
        else:
            live.fail(reason=attempt.error, by_holder=False)
        return attempt


def _produced_result(outcome: "HarnessOutcome") -> AgentResultBlob:
    """The envelope the interrupted run had already emitted, or ``{}`` if it emitted none."""
    from teatree.agents.runner_result import ResultEnvelopeError, parse_result

    try:
        return parse_result(outcome.agent_text)
    except ResultEnvelopeError as exc:
        logger.warning("Interrupted run produced a malformed result envelope: %s", exc)
        return exc.last_complete


def _record_landed(task: Task, *, evidence: str, lease_loss: str, usage: "AttemptUsage | None" = None) -> TaskAttempt:
    """Record the outcome *task*'s own phase evidence supports, not the lost lease.

    A lost lease says the LEASE lapsed; it says nothing about the work. When the phase's
    output demonstrably landed, recording ``failed`` / ``lease_lost`` feeds the auto-repair
    sweep a "re-do this" signal for completed work and inflates the environmental-failure
    rate. The attempt is recorded exit-0 carrying both the evidence and the lease loss, so
    the interruption stays visible without being the verdict.

    The caller holds the lock for this claim or its orphan release. The evidence already
    establishes that the phase reached its target, so retirement skips the FSM transition.
    """
    attempt = record_interrupted_attempt(
        task, summary=f"phase landed despite a lost lease — {evidence}; {lease_loss}", usage=usage
    )
    task.status = Task.Status.COMPLETED
    task.clear_claim()
    task.save(update_fields=["status", *RELEASED_CLAIM])
    logger.warning("Task %s lost its lease but its phase landed: %s", task.pk, evidence)
    return attempt


def _record_failure(
    task: Task,
    *,
    exit_code: int = 1,
    error: str = "",
    result: AgentResultBlob | None = None,
    usage: "AttemptUsage | None" = None,
) -> TaskAttempt:
    """Record a FAILED attempt carrying *error* and whatever spend it billed, and fail the task.

    ``usage`` is ``None`` only where the failure happened BEFORE any turn was billed, which
    keeps the spend columns NULL rather than zero — see :func:`usage_fields`.
    """
    with transaction.atomic():
        live = locked_run_task(task, allow_unclaimed=True)
        attempt = _failed_attempt(task, exit_code=exit_code, error=error, result=result, usage=usage, late=live is None)
        if live is not None:
            task.fail(reason=error, by_holder=True)
        return attempt


def _failed_attempt(  # noqa: PLR0913  # gate-relax[complexity_suppression]: each keyword is one column of the attempt it records.
    task: Task,
    *,
    exit_code: int = 1,
    error: str,
    result: AgentResultBlob | None,
    usage: "AttemptUsage | None",
    late: bool = False,
) -> TaskAttempt:
    from teatree.agents.attempt_recorder import usage_fields, with_transport_records

    return TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        started_at=work_started_at(task),
        exit_code=exit_code,
        error=error,
        late_interruption=late,
        result=with_transport_records(result, usage),
        **usage_fields(usage, task=task),
    )
