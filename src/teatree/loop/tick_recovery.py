"""Boot/tick recovery sweeps and post-dispatch side-effects.

Split out of ``tick.py`` to keep the orchestrator under the module-
health LOC gate. These helpers run on either side of the dispatch
step: ``_reap_stale_task_claims`` before scanners fan out (recovering
orphaned ticket state), and the agent/mechanical helpers after dispatch
produces actions.
"""

import fcntl
import logging
import os
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.loop.tick_budget import bounded_pass, pass_spent
from teatree.paths import data_dir_root
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.loop.tick import TickReport

logger = logging.getLogger(__name__)

RECOVERY_PRELUDE_INTERVAL_SECONDS = 60
#: One prelude step's share of the tick, kept under the interval so two ticks never walk one slice at once.
RECOVERY_STEP_SECONDS = 45.0
_RECOVERY_STAMP_NAME = "recovery-prelude.stamp"


def _recovery_stamp_path() -> Path:
    return data_dir_root() / _RECOVERY_STAMP_NAME


def _stamped_at(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _recovery_prelude_due() -> bool:
    stamp = _recovery_stamp_path()
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(stamp, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "r+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            previous = _stamped_at(handle.read())
            now = time.time()
            if previous is not None and 0 <= now - previous < RECOVERY_PRELUDE_INTERVAL_SECONDS:
                logger.debug("Recovery prelude skipped inside interval: %s", stamp)
                return False
            handle.seek(0)
            handle.truncate()
            handle.write(str(now))
            handle.flush()
            os.fsync(handle.fileno())
            handle.seek(0)
            if handle.read().strip() != str(now):
                warn_throttled(
                    logger,
                    f"recovery-prelude-stamp:{stamp}",
                    "Recovery prelude stamp %s could not be verified; running recovery",
                    stamp,
                )
            return True
    except (OSError, ValueError) as exc:
        warn_throttled(
            logger,
            f"recovery-prelude-stamp:{stamp}",
            "Recovery prelude stamp %s unreadable or unwritable: %s; running recovery",
            stamp,
            exc,
        )
        return True


def _retry_recovery_prelude() -> None:
    stamp = _recovery_stamp_path()
    try:
        descriptor = os.open(stamp, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "r+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.seek(0)
            handle.truncate()
            handle.write("0")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        logger.exception("Recovery prelude stamp %s could not be reset after a sweep failure", stamp)


#: The sweeps that mint or reopen work; the boot sweeps hold their own task half, so they run under any posture.
_REDISPATCH_SWEEPS = frozenset(
    {
        "recovery:transient_requeue",
        "recovery:unplanned_redispatch",
        "recovery:stuck_redispatch",
        "recovery:shipping_hold_settle",
        "recovery:reply_replay",
    }
)


def _redispatch_block_reason(errors: dict[str, str] | None) -> str:
    """Why re-dispatch must wait — the claim composition, failing CLOSED when it cannot be read."""
    from teatree.core.managers import claim_admission_block_reason

    try:
        return claim_admission_block_reason()
    except Exception as exc:
        logger.exception("Recovery admission read failed; re-dispatch waits for a readable verdict")
        reason = f"{type(exc).__name__}: {exc}"
        if errors is not None:
            errors["recovery:admission"] = reason
        return reason


def _reap_stale_task_claims(errors: dict[str, str] | None = None) -> None:
    """Run each due recovery sweep independently and record failures.

    Chains :func:`teatree.core.worktree.recovery_sweeps.run_boot_sweeps` (the single
    SSOT, shared with ``t3 recover``), :func:`~teatree.loop.transient_requeue.requeue_transient_failed`
    (the bounded reopen of transient-FAILED tasks a crashed-session boot sweep never
    rescues), :func:`~teatree.loop.unplanned_ticket_redispatch.redispatch_unplanned_tickets`
    (the drain of tickets the plan gate refused before intake scheduled planning),
    :func:`~teatree.loop.stuck_ticket_redispatch.redispatch_stuck_tickets`
    (the bounded re-dispatch of stuck non-terminal tickets), and
    :func:`~teatree.loop.question_drain.drain_pending_questions` (the deferred-question
    backlog's automated drain plus its age backstop),
    :func:`~teatree.loop.reply_replay.replay_card_replies` (a card-thread reply whose
    first binding was skipped is bound again), and
    :func:`~teatree.core.answering.appliers.apply_answered` (each answered card reaches
    its registered applier once), and :func:`~teatree.core.intake.ticket_start_approval.sweep`
    (the start card of each ticket an admin has not approved). The loop-layer sweeps
    compose the ``agents``/``core`` surfaces, so they run here rather than in the
    core-only ``run_boot_sweeps``.

    Each sweep runs in its OWN ``try`` so ANY exception from the FIRST never skips the
    rest. The catch is the broad ``Exception``: a sweep can raise more than
    ``RuntimeError`` — a ``DatabaseError`` on a poison row, a ``ValueError`` from a
    classifier — and an unhandled one would abort the whole recovery step. A failure is
    logged and recorded in *errors* (rendered in the tick's ``action_needed``), so a
    DB-blocked pytest-django harness still renders (its ``RuntimeError: Database access
    not allowed`` lands in *errors* exactly as before) while a real recovery failure
    surfaces loudly instead of freezing the factory in silence.

    The sweeps in :data:`_REDISPATCH_SWEEPS` are skipped while no claim is admitted (the
    ``off`` posture, a quiescing worker), so a stopped fleet re-creates no work.
    """
    from teatree.core.review.stale_tasks import retire_stale_reviews

    try:
        retire_stale_reviews()
    except Exception as exc:
        logger.exception("Stale review retirement failed")
        if errors is not None:
            errors["recovery:stale_reviews"] = f"{type(exc).__name__}: {exc}"
    if not _recovery_prelude_due():
        return
    from django.core.exceptions import ImproperlyConfigured

    from teatree.agents.result_effects import recover_result_effects
    from teatree.agents.review_awaiting_checks import record_reviews_whose_checks_ended
    from teatree.core.answering import appliers, escalation
    from teatree.core.intake import ticket_start_approval
    from teatree.core.overlay_loader import get_all_overlays
    from teatree.core.worktree.recovery_sweeps import run_boot_sweeps
    from teatree.loop import (
        question_drain,
        reply_replay,
        shipping_hold_settle,
        stuck_ticket_redispatch,
        transient_requeue,
        unplanned_ticket_redispatch,
    )

    try:
        sweep_hooks = [overlay.stuck_ticket_sweep for overlay in get_all_overlays().values()]
    except ImproperlyConfigured:
        sweep_hooks = []
    stuck_sweep = next(
        (hook for hook in sweep_hooks if hook is not None), stuck_ticket_redispatch.redispatch_stuck_tickets
    )
    sweeps: tuple[tuple[str, Callable[[], object]], ...] = (
        # First, so a later step that spends the tick never keeps a held ticket from its start card.
        ("recovery:start_approval", partial(ticket_start_approval.sweep, spent=pass_spent)),
        ("recovery:boot_sweeps", run_boot_sweeps),
        ("recovery:result_effects", recover_result_effects),
        ("recovery:transient_requeue", transient_requeue.requeue_transient_failed),
        ("recovery:reviews_awaiting_checks", partial(record_reviews_whose_checks_ended, spent=pass_spent)),
        # Ordered BEFORE stuck_redispatch: it lifts a plan-gate-stranded ticket to WORK_STARTED,
        # which is the rung stuck_redispatch picks tickets up at, so the two compose in one
        # tick rather than two.
        ("recovery:unplanned_redispatch", unplanned_ticket_redispatch.redispatch_unplanned_tickets),
        ("recovery:stuck_redispatch", stuck_sweep),
        ("recovery:shipping_hold_settle", shipping_hold_settle.settle_held_tickets),
        ("recovery:question_drain", question_drain.drain_pending_questions),
        ("recovery:escalation_deadline", escalation.settle_expired_escalations),
        ("recovery:reply_replay", reply_replay.replay_card_replies),
        ("recovery:apply_answered", appliers.apply_answered),
    )
    sweep_errors: dict[str, str] = {}
    blocked = _redispatch_block_reason(sweep_errors)
    out_of_budget = [
        label
        for label, sweep in sweeps
        if not (blocked and label in _REDISPATCH_SWEEPS) and not _run_step(label, sweep, sweep_errors)
    ]
    if blocked:
        logger.info("Recovery sweeps %s skipped: %s", sorted(_REDISPATCH_SWEEPS), blocked)
    if out_of_budget:
        logger.warning("Recovery sweeps %s wait for the next tick: this tick has no budget left", out_of_budget)
    if errors is not None:
        errors.update(sweep_errors)
    if sweep_errors or out_of_budget:
        _retry_recovery_prelude()


def _run_step(label: str, sweep: "Callable[[], object]", errors: dict[str, str]) -> bool:
    """Run one prelude step inside its own share of the tick; ``False`` when the tick had none left for it."""
    with bounded_pass(RECOVERY_STEP_SECONDS):
        if pass_spent():
            return False
        try:
            sweep()
        except Exception as exc:
            logger.exception("Recovery sweep %s failed", label)
            errors[label] = f"{type(exc).__name__}: {exc}"
    return True


def _persist_agent_dispatches(report: "TickReport") -> None:
    """Convert ``kind="agent"`` actions into Ticket + Task DB rows.

    The DB is the dispatch queue; the ``t3 worker`` claims each pending
    Task and runs it headlessly. The statusline is purely visual and never
    an orchestration channel.

    Idempotent: if a Ticket already exists for ``(role, issue_url)`` with
    a non-completed reviewing/coding Task, no new rows are created. The
    bidirectional ``ReviewerPrsScanner`` cache (updated when the review
    Task completes) prevents re-spawning at the same SHA.
    """
    from teatree.loop.persistence import persist_agent_actions

    try:
        # Thread the report's error sink so a dropped/failed per-zone persist records
        # ``errors["persist:<zone>"]`` (rendered in action_needed) rather than a silent
        # ``logger.debug``.
        persist_agent_actions(report.actions, errors=report.errors)
    except Exception as exc:
        logger.exception("Persisting agent dispatches failed")
        report.errors["dispatch_persist"] = f"{type(exc).__name__}: {exc}"


def _execute_mechanical(report: "TickReport") -> None:
    """Execute inline mechanical actions (ticket completions, etc.).

    Runs after dispatch but before statusline render so the statusline
    reflects the post-transition state. Errors are captured in
    ``report.errors`` — they never abort the tick.
    """
    from teatree.loop.mechanical import HANDLERS

    for action in report.actions:
        if action.kind != "mechanical":
            continue
        handler = HANDLERS.get(action.zone)
        if handler is not None:
            try:
                handler(action.payload)
            except Exception as exc:
                label = f"{action.zone}[{action.payload.get('ticket_id', '?')}]"
                logger.exception("Mechanical action %s failed", label)
                report.errors[label] = f"{type(exc).__name__}: {exc}"
