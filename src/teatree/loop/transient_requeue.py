"""Bounded auto-requeue of failed tasks.

The recovery table chooses transient retries, one corrective retry, or a halt.
Every reopen is bounded by the per-phase repair budget, a critic's by its dispatch budget. A halted task keeps
its failure and a durable stamp; factory health reports it until the work
is superseded or the ticket settles. No owner question is created here.

A completed phase artifact, a live successor, a moved review target, a
cancelled task, and a timed usage-window reset retain their distinct disposal
paths. The sweep catches errors per task so one poison row cannot stop peers.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from itertools import takewhile

from django.db import transaction
from django.utils import timezone

from teatree.agents.credential_policy import PLANS_ONLY_MARKER
from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.core.config_self_repair import SELF_REPAIR_STAMP, ConfigRepair
from teatree.core.forge_url import is_loop_row_url, is_synthetic_ticket_url
from teatree.core.managers_task_claim import redispatch_window
from teatree.core.modelkit.failure_stalls import stall_fingerprints
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import (
    MOVED_TARGET_KINDS,
    PLAN_STALE_PREFIX,
    FailureKind,
    RecoveryStrategy,
    classify_failure,
    recovery_strategy,
)
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.review_target import (
    MOVED_REVIEW_RETRY_HEADS_KEY,
    REVIEW_RETRY_HEAD_KEY,
    review_target_for_task,
)
from teatree.core.models.stall_escalation import stall_facts
from teatree.core.models.task_phase_slot import retry_failed_phase
from teatree.core.models.task_repair_queries import phase_attempts, ticket_phase_observations
from teatree.core.models.ticket_external_review import requeue_candidates
from teatree.core.repair_loop import (
    IterationStalled,
    MaxIterationsExceeded,
    RepairHalt,
    adjacent_work_attempts,
    requeue_verdict,
)
from teatree.llm.anthropic_limits import LimitCause, recoverable_exhaustion_cause, window_horizon
from teatree.loop.config_self_repair import repair_for_error
from teatree.loop.transient_requeue_correction import CORRECTIVE_MARKER as _CORRECTIVE_MARKER
from teatree.loop.transient_requeue_correction import (
    corrective_note,
    refusal_correction_left,
    retry_review_contract,
    wrong_head_retry_head,
)
from teatree.loop.transient_requeue_critic import critic_dispatch_halt, park_if_critic_settled
from teatree.loop.transient_requeue_disposal import (
    DeadArtifactReads,
    park_if_live_successor,
    park_moved_target,
    read_dead_artifact,
    retire_if_dead_artifact,
    stale_plan_halt_reason,
)
from teatree.loop.transient_requeue_halt import (
    _escalate_once,
    _is_review_anchor,
    _latest_attempt,
    _latest_error,
    _stamp_halt,
    spent_retries_halt,
)
from teatree.loop.transient_requeue_halt import escalation_marker as _escalation_marker

logger = logging.getLogger(__name__)

escalation_marker = _escalation_marker


@dataclass(frozen=True, slots=True)
class _RouteReads:
    artifact: DeadArtifactReads
    repair: ConfigRepair | None


def _read_route(task: Task) -> _RouteReads:
    """What routing *task* reads, taken before its write window: the harness registry behind a repair cold-imports."""
    return _RouteReads(artifact=read_dead_artifact(task), repair=repair_for_error(_latest_error(task)))


def requeue_transient_failed() -> int:
    """Reopen eligible failures and stamp the halted ones for factory health."""
    from contextlib import nullcontext

    from django.core.exceptions import ImproperlyConfigured

    from teatree.agents.harness_dispatch import _skill_route_selection
    from teatree.core.managers_task_claim import claim_admission_block_reason
    from teatree.core.overlay_loader import get_all_overlays

    if claim_admission_block_reason():
        return 0
    try:
        requeues = (overlay.requeue for overlay in get_all_overlays().values())
        requeue = next((hook for hook in requeues if hook is not None), None)
    except ImproperlyConfigured:
        requeue = None
    now = timezone.now()
    reopened = 0
    for task in _non_terminal_failed_tasks():
        # Per-item fault isolation: a single poison row (a corrupt attempt, a
        # classifier blow-up, a scheduling error) must NOT abort the sweep and strand
        # every OTHER loop's FAILED tasks. Record the failure loudly and move on.
        try:
            if task.ticket.active_wait(now):
                continue
            with (
                requeue.facts(task, _latest_attempt(task), _skill_route_selection)
                if requeue is not None
                else nullcontext()
            ):
                reads = _read_route(task)
                with redispatch_window() as refusal:
                    if refusal:
                        continue
                    reopened += _route_under_ticket_lock(task, now=now, reads=reads)
        except Exception:
            logger.exception(
                "Transient-requeue skipped task %s (ticket %s) after an unexpected error",
                task.pk,
                task.ticket_id,
            )
    return reopened


def _route_under_ticket_lock(task: Task, *, now: datetime, reads: _RouteReads) -> int:
    with transaction.atomic():
        task.ticket = Ticket.objects.select_for_update().get(pk=task.ticket_id)
        if task.ticket.active_wait() or not Task.objects.filter(pk=task.pk, status=Task.Status.FAILED).exists():
            return 0
        return _route_failed_task(task, now=now, reads=reads)


def _route_by_overlay(task: Task) -> int | None:
    """What the installed overlay's own route did with *task*; ``None`` when it has none for it."""
    from django.core.exceptions import ImproperlyConfigured

    from teatree.agents.harness_dispatch import _skill_route_selection
    from teatree.core.overlay_loader import first_offer

    try:
        requeue = first_offer(lambda overlay: overlay.requeue)
    except ImproperlyConfigured:
        return None
    if requeue is None or not (sweep := requeue.route_for_task(task, _latest_attempt(task), _skill_route_selection)):
        return None
    if sweep.reopen:
        return _reopen(task)
    _escalate_once(task, reason=sweep.reason)
    return 0


def _route_failed_task(task: Task, *, now: datetime, reads: _RouteReads) -> int:
    """Route one failed task to recovery or a recorded halt; return the reopen count.

    Isolated per task so :func:`requeue_transient_failed` can wrap it in a single
    ``try`` and keep sweeping when one row raises — a terminal FAILED task on a
    non-terminal ticket is still recorded (reopened, disposed, retried, or
    halted), and one row cannot take the whole tick down with it.
    """
    error = _latest_error(task)
    if (
        retire_if_dead_artifact(task, reads.artifact)
        or _answer_moved_target(task, error=error)
        or park_if_live_successor(task)
        or park_if_critic_settled(task, error=error)
        or _park_cancelled(task, error=error)
    ):
        task.ticket.pop_task_thread(int(task.pk))
        return 0
    if (routed := _route_by_overlay(task)) is not None:
        return routed
    if not error:
        # No recorded error → neither transient nor deterministic; must not freeze.
        _escalate_once(task, reason="failed with no recorded error")
        return 0
    return _route_by_kind(task, error, now=now, reads=reads)


def _route_by_kind(task: Task, error: str, *, now: datetime, reads: _RouteReads) -> int:
    kind = classify_failure(error)
    review_credential_retry = (
        _is_review_anchor(task)
        and kind in {FailureKind.CREDENTIAL_EXHAUSTED, FailureKind.CREDENTIAL_MISSING}
        and PLANS_ONLY_MARKER not in task.execution_reason
        and get_effective_settings(task.ticket.overlay or None).agent_harness_provider
        in {None, AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY}
    )
    # The kind is re-derived rather than read off the attempt, so a row classified by an older
    # build cannot route on a stale kind.
    strategy = recovery_strategy(kind)

    if review_credential_retry:
        return _reopen(task, plans_only=True)

    if strategy is RecoveryStrategy.RETRY:
        return _retry_failed_task(task, kind)

    if (cause := recoverable_exhaustion_cause(error)) is not None:
        return _requeue_on_window_reset(task, cause, now=now)
    return _handle_deterministic(task, strategy, repair=reads.repair)


def _retry_failed_task(task: Task, kind: str) -> int:
    if not Task.objects.filter(pk=task.pk, status=Task.Status.FAILED).exists():
        return 0
    spent = spent_retries_halt(task, kind)
    halt = (_budget_halt_reason(task) or spent) if spent else critic_dispatch_halt(task, fallback=_budget_halt_reason)
    if halt is None:
        return _reopen(task)
    _escalate_once(task, reason=halt)
    return 0


def _answer_moved_target(task: Task, *, error: str) -> bool:
    """Park a run whose target moved under it, first queuing the recovery nothing else arms; ``True`` if handled.

    A stale plan is owed a planning pass and an author ticket's own review of a PR that moved is
    owed a fresh review; no sweep arms either, least of all for a ticket with an open PR. A
    reviewer ticket's moved head is re-armed by the PR sweep, so it is only parked. The recovery
    uses the work budget or the stale-plan cycle bound; an exhausted one halts internally.
    """
    kind = classify_failure(error)
    if kind not in MOVED_TARGET_KINDS:
        return False
    recovery = _moved_target_recovery(task, kind=kind, error=error)
    if recovery is None:
        park_moved_target(task)
        return True
    halt: str | RepairHalt | None = _budget_halt_reason(task)
    if halt is None and kind == FailureKind.PLAN_STALE:
        halt = stale_plan_halt_reason(task)
    if halt is None:
        try:
            recovery()
        except InvalidTransitionError as exc:
            halt = f"could not queue the recovery for a target that moved: {exc}"
    if halt is None:
        park_moved_target(task)
    else:
        _escalate_once(task, reason=halt)
    return True


def _park_cancelled(task: Task, *, error: str) -> bool:
    """An operator's cancel is a decision already made, so the row is parked and nobody is asked about it."""
    if classify_failure(error) != FailureKind.CANCELLED:
        return False
    _stamp_halt(task)
    return True


def _moved_target_recovery(task: Task, *, kind: str, error: str) -> Callable[[], Task] | None:
    ticket = task.ticket
    if kind == FailureKind.PLAN_STALE:
        return partial(ticket.schedule_plan_reaffirm, refusal=error.removeprefix(PLAN_STALE_PREFIX), parent_task=task)
    target = review_target_for_task(task)
    if target is not None and target.bind_live_head:
        return partial(ticket.schedule_review, parent_task=task)
    return None


def _requeue_on_window_reset(task: Task, cause: LimitCause, *, now: datetime) -> int:
    """Reopen an exhaustion-killed task once its window has reset; else leave it FAILED.

    A task that died on a subscription session/weekly or transient rate limit is
    window-recoverable: capacity RETURNS at a known horizon after the failure. Once
    ``window_horizon(cause)`` has elapsed since the last failed attempt, the task is
    reopened within the budget (an over-budget one is halted with a health signal, never
    retried forever). Before the horizon it is left FAILED and re-checked on a later tick
    — NOT escalated, because a capacity dip is not a doomed defect. Returns the reopen
    count (0 or 1).

    The horizon is anchored on the last attempt's ``ended_at`` when present, else on its
    ``started_at``. A crashed / killed attempt can land FAILED having never recorded
    ``ended_at``. ``started_at`` is ``auto_now_add`` so it is always set — anchoring on
    it makes the window elapse from a slightly earlier instant, which requeues the task
    rather than leaving it FAILED for good.
    """
    horizon = window_horizon(cause)
    last = _latest_attempt(task)
    if horizon is None or last is None:
        return 0
    anchor = last.ended_at or last.started_at
    if anchor + horizon > now:
        return 0
    halt = _budget_halt_reason(task)
    if halt is not None:
        _escalate_once(task, reason=halt)
        return 0
    return _reopen(task)


def _handle_deterministic(task: Task, strategy: RecoveryStrategy, *, repair: ConfigRepair | None) -> int:
    """Self-repair, corrective-retry, or halt a non-retried failure. Return the reopen count.

    The table says whether a bounded correction MAY apply to this kind; the two correction seams
    keep their own eligibility predicates (one valid resolution, one spent retry, the phase gate),
    and a correction they decline still records a halt rather than freezing.
    """
    if classify_failure(_latest_error(task)) == FailureKind.CAPABILITY_MISSING:
        _stamp_halt(task)
        task.ticket.pop_task_thread(int(task.pk))
        return 0
    correctable = strategy is RecoveryStrategy.CORRECTIVE_RETRY
    if correctable:
        repaired = _self_repair_reopen(task, repair)
        if repaired is not None:
            return repaired
    note = _corrective_note(task) if correctable else None
    halt = critic_dispatch_halt(task, fallback=_budget_halt_reason) if note is not None else _budget_halt_reason(task)
    if halt is not None:
        _escalate_once(task, reason=halt)
        return 0
    if note is not None:
        return _corrective_reopen(task, note)
    _escalate_once(task, reason="deterministic failure")
    return 0


def _self_repair_reopen(task: Task, repair: ConfigRepair | None) -> int | None:
    """Correct a single-valid-resolution config breach and reopen *task*; ``None`` if it must page.

    The ruling: a repair-halt condition with exactly one valid resolution
    carries no decision, so it is corrected and logged rather than DM'd to the
    owner. Over-suppression is foreclosed on both sides — the correction is loud
    (WARNING log + the durable :data:`~teatree.loop.config_self_repair.SELF_REPAIR_STAMP`
    the dashboard's configuration band renders), and it fires at most ONCE per
    task, so a breach that survives its own repair escalates normally.
    """
    if repair is None or SELF_REPAIR_STAMP in task.execution_reason:
        return None
    new_reason = f"{task.execution_reason}\n{repair.stamp()}".strip()
    return retry_failed_phase(task, execution_reason=new_reason, prepare=repair.apply)


def _corrective_note(task: Task) -> str | None:
    error = _latest_error(task)
    if head := wrong_head_retry_head(error):
        dispatch = task.auto_review_dispatches.order_by("-pk").first()  # ty: ignore[unresolved-attribute]
        retried_heads = task.ticket.extra.get(MOVED_REVIEW_RETRY_HEADS_KEY, {})
        if (
            dispatch is not None
            and dispatch.head_sha == head
            and isinstance(retried_heads, dict)
            and head in retried_heads
        ):
            return None
    return corrective_note(task, error)


def _corrective_reopen(task: Task, note: str) -> int:
    """Append the emit-the-envelope instruction only when the retry wins the phase."""
    stamped = f"{_CORRECTIVE_MARKER} {note}"
    head = wrong_head_retry_head(_latest_error(task))
    reason = retry_review_contract(task, head) if head else task.execution_reason
    new_reason = f"{reason}\n{stamped}".strip() if reason else stamped
    with transaction.atomic():
        reopened = retry_failed_phase(task, execution_reason=new_reason)
        if reopened and head:
            task.ticket.merge_extra(merge_into_dicts={REVIEW_RETRY_HEAD_KEY: {str(task.pk): head}})
    return reopened


def _non_terminal_failed_tasks() -> list[Task]:
    """FAILED tasks the requeue still takes (:func:`requeue_candidates`), attempts prefetched.

    Dropping the parked rows keeps the per-tick scan bounded as dead letters pile up; prefetching ``attempts`` removes
    the per-task N+1 that :func:`_latest_error` would otherwise issue for every FAILED row.
    """
    return requeue_candidates(Task.objects.select_related("ticket").prefetch_related("attempts"))


def _capped_iterations(task: Task, attempts: list[TaskAttempt]) -> int:
    if not is_loop_row_url(task.ticket.issue_url, own_turns=True):
        return len(attempts)
    return sum(1 for _ in takewhile(lambda attempt: attempt.outcome in TaskAttempt.FAILED_OUTCOMES, reversed(attempts)))


def rewrite_owed(task: Task) -> bool:
    """Whether the requeue still reopens failed *task* with a note on its counted refusal, behind its own gates.

    The same reads the requeue makes: a failed row it still takes, no active wait on its ticket, the latest error the
    requeue reads, which falls back to the failure reason, and a phase whose budget does not halt it.
    """
    if not requeue_candidates(Task.objects.filter(pk=task.pk)) or task.ticket.active_wait():
        return False
    return refusal_correction_left(task, _latest_error(task)) and _budget_halt_reason(task) is None


def _budget_halt_reason(task: Task) -> RepairHalt | None:
    """Return the loud halt reason if *task*'s phase is out of budget, else ``None`` (may requeue).

    Uses the pure :func:`~teatree.core.repair_loop.requeue_verdict` over the SAME
    recorded attempts the reclaim path budgets on, WITHOUT the escalation side
    effect of ``Task.check_requeue_allowed`` — this sweep escalates both the cap
    AND the stall itself (idempotently), which that helper does only for the
    stall.

    A CAUSELESS attempt is dropped from the stall comparison: this sweep's own
    corrective retry is what produces the second no-envelope attempt, so counting it made
    the halt an artifact of the repair rather than an observation about the work.

    The CAP is skipped for a synthetic cadence-anchor ticket (``architectural_review``,
    …): ``PhaseCadence`` re-fires such a ticket's phase forever by design, so a lifetime
    attempt count is not a doom signal there. A loop's other turn rows (the standing coordinator)
    are capped by the FAILED attempts since their last healthy turn, since healthy turns only measure their age.
    Stall detection stays live either way.
    """
    attempts = phase_attempts(task)
    adjacent = adjacent_work_attempts(attempts, ticket_phase_observations(task.ticket_id, task.phase))
    last_two = stall_fingerprints((a.failure_kind, a.error_fingerprint) for a in adjacent)
    if refusal_correction_left(task, _latest_error(task)):
        last_two = []
    try:
        requeue_verdict(
            ticket_id=task.ticket.pk,
            phase=normalize_phase(task.phase),
            iteration_count=_capped_iterations(task, attempts),
            last_two_fingerprints=last_two,
            stall_facts=partial(stall_facts, attempts),
            ticket=task.ticket,
        )
    except IterationStalled as exc:
        return exc.halt
    except MaxIterationsExceeded as exc:
        if is_synthetic_ticket_url(task.ticket.issue_url):
            return None
        return exc.halt
    return None


def _reopen(task: Task, *, plans_only: bool = False) -> int:
    reason = f"{task.execution_reason}\n{PLANS_ONLY_MARKER}".strip() if plans_only else None
    return retry_failed_phase(task, execution_reason=reason)
