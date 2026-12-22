"""Atomic claim + lease-renewal over ``Task`` — the compare-and-swap shape.

The per-instance claim/lease half of the task lifecycle: :func:`claim` takes an
existing row (a fresh PENDING task or a reclaimable expired-lease orphan),
:func:`renew_lease` heartbeats this worker's live claim, and
:func:`complete_claimed` hands the claim back terminally. All three are
compare-and-swaps — never an unguarded read-then-write — so exactly one concurrent
caller wins. Split out of ``task.py`` (which is at its module-health LOC cap) —
the thin ``Task`` methods delegate here. The functions take a ``Task`` and reach
the model class through the instance, so this module needs no runtime import of
``Task`` and stays cycle-free (task.py imports it at module level).
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.claim_liveness import RELEASED_CLAIM, ClaimOwner, current_owner, driving, holder_confirmed_dead
from teatree.core.managers_task_claim import TaskClaim
from teatree.core.modelkit.db_retry import wait_out_locked_writes
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, classify_failure
from teatree.core.models.checkout_exit import forget_checkout_exit, prepared_checkout_exit
from teatree.core.models.errors import InvalidTransitionError, LeaseLostError, ReviewCompletionRefusedError
from teatree.core.models.plan_decision import irrelevance_of
from teatree.core.models.review_target import review_completion_refusal
from teatree.core.models.task_claim_identity import claim_fields, locked_run_task
from teatree.core.models.task_claim_identity import claim_generation as _claim_generation

if TYPE_CHECKING:
    from teatree.core.models.task import Task

logger = logging.getLogger(__name__)
claim_generation = _claim_generation

#: The lease every HEARTBEAT-RENEWED claim takes, in place of :func:`claim`'s 300s default.
#: The renewal is an asyncio task on the same event loop the agent drives, so a starved box
#: stretches the nominal 60s sleep: at 300s the first renewal can slip past expiry, the lease
#: lapses, :func:`~teatree.core.managers_task_sweeps.reclaim_orphaned_claims` re-queues the
#: still-running task, and the live attempt aborts having discarded whatever it produced — a
#: self-inflicted reclaim, not a second executor. 15x the heartbeat interval buys ~15min of
#: continuous starvation before a false lapse. Claim sites that never heartbeat keep the 300s
#: default, whose whole point is that a dead owner's row frees up quickly. Kept equal to
#: ``agents.runner._LEASE_SECONDS`` by a drift guard, since core cannot import the agents layer.
HEARTBEAT_MATCHED_LEASE_SECONDS = 900


def window_parked(task: "Task", now: datetime | None = None) -> bool:
    """Whether *task* sits behind an unelapsed usage-window park gate.

    The single-row twin of :func:`~teatree.core.managers_task_claim._claimable_now_q`, for
    the seams that hold ONE instance rather than a queryset (the ``post_save`` headless
    auto-enqueue, the lost-claim diagnosis below). Kept as one expression both spellings
    share so "is there work" and "may this be re-dispatched" can never disagree.
    """
    return _parked_until(task, now) is not None


def _parked_until(task: "Task", now: datetime | None = None) -> datetime | None:
    """The UNELAPSED park deadline, or ``None`` when *task* is not parked.

    The value-returning form of :func:`window_parked`, which delegates to it — so
    the two can never disagree (the single-expression property that function's
    docstring names), while a caller that must RENDER the deadline gets it without
    re-reading a nullable field the boolean already proved non-null.
    """
    deadline = task.not_before
    if deadline is not None and deadline > (now or timezone.now()):
        return deadline
    return None


@contextmanager
def drive_claim(task: "Task") -> Generator[None]:
    """Mark *task* as executing — in-process AND cross-process.

    Pairs :func:`~teatree.core.claim_liveness.driving` (the in-memory registry a
    same-process sweep like ``reap_stuck_runs`` reads directly) with a
    persisted ``owner_driving_since`` timestamp: the twin a sweep running in a
    SEPARATE ``loops_tick`` subprocess reads instead, since nothing there can see
    this process's own memory. ``run_boot_sweeps``' two claim sweeps
    (``reclaim_orphaned_claims`` / ``reap_stale_claims``) run ONLY in that
    subprocess in production — the in-memory registry alone never reaches them,
    so a live-but-stalled row would be reclaimed and duplicated.

    Written once at entry and cleared once at exit — never renewed — so a
    memory-thrashed event loop that cannot heartbeat still recorded it before the
    stall began. A crash that skips the ``finally`` leaves it stuck set; the reader
    (:func:`~teatree.core.claim_liveness.owner_is_executing`) trusts a stale value
    only while ``owner_pid`` is independently provable alive, so a genuinely dead
    owner's row still reclaims normally.

    The clear is a compare-and-set on the timestamp this drive wrote, so an older drive
    exiting never wipes a newer drive's marker, and it waits out a locked database so a
    finished drive is never left marked as executing.
    """
    started = timezone.now()
    type(task).objects.filter(pk=task.pk).update(owner_driving_since=started)
    try:
        with driving(task.pk):
            yield
    finally:
        with wait_out_locked_writes():
            type(task).objects.filter(pk=task.pk, owner_driving_since=started).update(owner_driving_since=None)


def claim(
    task: "Task",
    *,
    claimed_by: str,
    claimed_by_session: str = "",
    lease_seconds: int = 300,
    cleanup_unknown_overlay: bool = False,
) -> None:
    """Atomically claim *task* — exactly one concurrent claimer wins.

    A single guarded conditional ``UPDATE ... WHERE pk=task AND <claimable>``
    whose affected-row count is the compare-and-swap token — NOT a
    read-then-write: two concurrent sessions passing the in-Python guard on
    the same stale view would both write, each believing it owned the task —
    so two sessions would work the same unit. The conditional UPDATE
    re-evaluates ``<claimable>`` at write time: exactly one writer
    matches one row, the loser updates zero.

    ``<claimable>`` is PENDING, or CLAIMED with an absent/expired lease (a
    dead owner's orphan — reclaimable). A CLAIMED task whose lease is still
    live is NOT claimable, so a healthy owner's claim is never stolen; a
    terminal task is never re-claimed. On a lost claim the current row is
    read back ONLY to raise the matching typed error — the claim *decision*
    is the atomic UPDATE's row count, never the read-back.

    ``claimed_by_session`` rides the SET clause only — never the ``<claimable>`` CAS
    predicate — exactly as ``claim_next_pending`` does, so the claim semantics are the
    same with or without a session. Writing it here (rather than leaving it untouched)
    is what keeps ``renew_lease``'s claim-generation CAS truthful: a re-claim of an
    expired-lease orphan overwrites the dead owner's stale session instead of leaving it
    to falsely satisfy the heartbeat predicate.

    A window-parked task (PENDING with ``not_before`` in the future) is NOT claimable
    until its window re-arms — the same ``_claimable_now_q`` predicate
    ``claim_next_pending`` honours, ANDed into the CAS here so the two claim paths can
    never disagree on "is there work". Without it a parked task claimed at entry would
    be pre-flight re-parked every drain, churning junk park attempts; with it the claim
    itself refuses a parked row and the drain never re-surfaces one.

    ``cleanup_unknown_overlay`` claims only a pending task on a ticket with no
    dispatchable overlay; it still respects a future park. Any other claim refuses a row the
    relevance rule rejects, naming why; the admission walk retires such a row.
    """
    status = task.Status
    now = timezone.now()
    status_q = Q(status=status.PENDING)
    if cleanup_unknown_overlay:
        if task.ticket.has_dispatchable_overlay():
            msg = "Cleanup claim requires an unknown overlay"
            raise InvalidTransitionError(msg)
    else:
        _refuse_irrelevant(task)
        status_q |= Q(status=status.CLAIMED) & (Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now))
    claimed = TaskClaim(claimed_by, claimed_by_session, lease_seconds).write(
        type(task).objects.filter(status_q), task.pk, now
    )
    if claimed is None:
        task.refresh_from_db()
        if task.status in status.terminal():
            msg = "Task already finished"
            raise InvalidTransitionError(msg)
        deadline = _parked_until(task, now)
        if task.status == status.PENDING and deadline is not None:
            msg = f"Task parked until {deadline.isoformat()}"
            raise InvalidTransitionError(msg)
        msg = "Task or ticket is being updated" if task.status == status.PENDING else "Task already claimed"
        raise InvalidTransitionError(msg)
    task.refresh_from_db()


def _refuse_irrelevant(task: "Task") -> None:
    if (reason := irrelevance_of(task)) is not None:
        msg = f"Task no longer needed: {reason}"
        raise InvalidTransitionError(msg)


def renew_lease(task: "Task", *, lease_seconds: int = 300) -> None:
    """Extend a claimed row only while it belongs to this worker's claim generation.

    The same write records the executing process and its heartbeat. When the comparison
    fails, the exception names the changed fields for every caller, including eval runs.
    A successful heartbeat needs no diagnostic read.
    """
    now = timezone.now()
    expires = now + timedelta(seconds=lease_seconds)
    owner_pid, owner_pid_namespace = current_owner()
    renewed = (
        type(task)
        .objects.filter(pk=task.pk, **claim_fields(task, renewal=True))
        .update(
            heartbeat_at=now,
            lease_expires_at=expires,
            owner_pid=owner_pid,
            owner_pid_namespace=owner_pid_namespace,
        )
    )
    if renewed != 1:
        raise LeaseLostError(describe_lease_loss(task, renewal=True))
    task.heartbeat_at = now
    task.lease_expires_at = expires
    task.owner_pid = owner_pid
    task.owner_pid_namespace = owner_pid_namespace


def _generation_holds(task: "Task") -> bool:
    """Whether the live row still carries the claim generation *task* was taken under.

    A guard read rather than a conditional ``UPDATE`` because the terminal write must
    stay an instance ``save()``: the terminal-task ``post_save`` receiver is what closes
    the session, and a queryset ``UPDATE`` would skip it. Both share the caller's
    ``atomic`` block, and the guard read locks the row, so the check cannot be overtaken.

    It answers a question about the CALLER's instance, so it is only as truthful as
    that instance's provenance: a long-held claim-time instance (the headless driver)
    is compared against a generation that genuinely moved, while a freshly re-read row
    would be compared against itself. An out-of-process caller therefore proves its
    generation with :func:`claim_generation` at its own boundary before recording.

    A holder instance (in-memory CLAIMED) also needs the live row still CLAIMED: a
    live-owner ``fail(by_holder=False)`` keeps the claim fields, so the generation alone
    cannot tell the holder from a fresh-reading operator or sweep on that row.
    """
    with transaction.atomic():
        return locked_run_task(task, allow_unclaimed=True) is not None


def _refuse_lost_lease(task: "Task") -> None:
    if not _generation_holds(task):
        raise LeaseLostError(describe_lease_loss(task))


@contextmanager
def atomic_after_checkout_exit(task: "Task", *, attest: bool = True, wait: bool = True) -> Generator[None]:
    """Open the write transaction only after the checkout exit, and only while this claim still holds."""
    try:
        _refuse_lost_lease(task)
        prepared_checkout_exit(task, attest=attest, wait=wait)
        with transaction.atomic():
            _refuse_lost_lease(task)
            yield
    except LeaseLostError:
        forget_checkout_exit()
        raise


_COMPLETED_FIELDS = ("status", "result_artifact_path")
#: Every field :func:`complete_claimed` writes on its task, so a caller whose completion rolled back can put them back.
COMPLETION_FIELDS = (*_COMPLETED_FIELDS, *RELEASED_CLAIM)


def complete_claimed(task: "Task", *, result_artifact_path: str) -> None:
    """Terminalize *task* COMPLETED — refused once its claim generation moved on.

    The completion half of the guard :func:`renew_lease` puts on the heartbeat, and
    the other half of the same double-spend: a worker whose lease lapsed while a
    rival reclaimed the row must not mark that row done — and auto-advance the
    ticket — for work it no longer owns. That is the "racing ``complete()``"
    :func:`renew_lease` already names as the harm.
    """
    _refuse_lost_lease(task)
    if normalize_phase(task.phase) in VERDICT_REVIEW_PHASES and (refusal := review_completion_refusal(task)):
        raise ReviewCompletionRefusedError(refusal)
    from teatree.core.models.worktree_occupancy import release_task_occupancy, task_occupancy_release_deferred

    exit_state = prepared_checkout_exit(task)
    with transaction.atomic():
        # Release BEFORE blanking claimed_by_session below — release_task_occupancy's
        # CAS matches on that exact session value.
        deferred = not exit_state.release if exit_state is not None else task_occupancy_release_deferred(task)
        if not deferred:
            release_task_occupancy(task, attested_state=exit_state.attested_state if exit_state else None)
        task.status = task.Status.COMPLETED
        task.result_artifact_path = result_artifact_path
        if not deferred:
            for field, released_value in RELEASED_CLAIM.items():
                setattr(task, field, released_value)
        task.save(update_fields=list(_COMPLETED_FIELDS if deferred else COMPLETION_FIELDS))


def _failure_details(reason: str) -> tuple[str, str]:
    failure_reason = reason.strip()
    if not failure_reason:
        msg = "Task.fail() requires a non-blank reason — a FAILED task must name its cause."
        raise ValueError(msg)
    return failure_reason, classify_failure(failure_reason)


def fail(task: "Task", *, reason: str, by_holder: bool) -> None:
    """Land *task* FAILED with a NAMED cause, releasing occupancy per *by_holder*.

    *reason* is a REQUIRED keyword, and that is the whole point: a task listing and a
    kanban card that render an error with no cause attached cannot tell a genuine
    review defect from a lost lease, a bad harness pin, or an exhausted credential.
    Making the reason un-omittable is what stops a NEW failure path from recording
    nothing — a caller that forgets it fails at the call site, not silently in the DB.
    The reason is classified once, here, into a
    :class:`~teatree.core.modelkit.task_failure_taxonomy.FailureKind`, so every reader shares
    one vocabulary instead of re-deriving a cause from free text.

    *by_holder* is likewise required, no default — a silent default would let a future
    third-party caller silently release a claim it has no evidence is dead. ``True`` is a
    SELF-report: the claim holder's own process reporting its own terminal result, which
    releases the occupancy claim unconditionally. ``False`` is a THIRD-PARTY fail — an
    operator cancel, ``ticket.rework()``, the MCP ``task_fail`` tool — which releases the claim ONLY once
    :func:`~teatree.core.claim_liveness.holder_confirmed_dead` positively proves the recorded
    owner is gone; otherwise the FAILED row's full claim record (``claimed_by``,
    ``claimed_by_session``, ``owner_pid``, ``owner_pid_namespace``, ``owner_driving_since``) is
    left INTACT rather than blanked, so a later evidence-reader (the liveness-aware
    :func:`~teatree.core.models.worktree_occupancy.terminal_task_pk` self-heal, a manual
    ``release-occupancy``) can still act on it once the owner genuinely dies, and a later CAS
    release can still session-match. Without this a live third-party holder's checkout is
    silently handed to a rival the instant the operator cancels.
    """
    failure_reason, failure_kind = _failure_details(reason)
    from teatree.core.models.worktree_occupancy import release_task_occupancy, task_occupancy_release_deferred

    exit_state = (
        prepared_checkout_exit(task, attest=_exit_attests(failure_kind), wait=failure_kind != FailureKind.CANCELLED)
        if by_holder
        else None
    )
    release_now = by_holder or holder_confirmed_dead(ClaimOwner.of(task))
    update_fields = ["status", "failure_reason", "failure_kind"]
    with transaction.atomic():
        deferred = (
            not exit_state.release if exit_state is not None else by_holder and task_occupancy_release_deferred(task)
        )
        if release_now and not deferred:
            # Release BEFORE blanking claimed_by_session below — release_task_occupancy's
            # CAS matches on that exact session value.
            release_task_occupancy(task, attested_state=exit_state.attested_state if exit_state else None)
            for field, released_value in RELEASED_CLAIM.items():
                setattr(task, field, released_value)
            update_fields.extend(RELEASED_CLAIM)
        task.status = task.Status.FAILED
        task.failure_reason = failure_reason
        task.failure_kind = failure_kind
        task.save(update_fields=update_fields)
    task.observe_transition("task.failed", cause=task.failure_kind)


def _exit_attests(kind: str) -> bool:
    return kind not in {FailureKind.CANCELLED, FailureKind.LEASE_EXPIRED}


def fail_claimed(task: "Task", *, reason: str) -> None:
    """Terminalize *task* FAILED — refused once its claim generation moved on.

    The failure twin of :func:`complete_claimed`: a lapsed worker landing a verdict on a unit a
    rival now owns burns the rival's repair-loop budget and terminalizes work that is still
    running. Always a SELF-report (``by_holder=True``): the only caller is a worker
    terminalizing the claim IT holds, guarded by the same claim-generation check
    ``complete_claimed`` uses. A third-party fail (an operator cancel, ``ticket.rework()``, MCP
    ``task_fail``) calls ``Task.fail(by_holder=False)`` directly instead — it has no claim
    generation of its own to guard, and it must NOT release a claim it does not hold evidence
    is dead. ``reap_stale_claims`` (the lease-expiry sweep) never calls ``fail()`` at all — its
    own CAS writes ``FAILED`` directly onto the ``Task`` row, relying on this same
    liveness-aware self-heal to release the row's occupancy claim later, if any.
    """
    _, failure_kind = _failure_details(reason)
    with atomic_after_checkout_exit(
        task, attest=_exit_attests(failure_kind), wait=failure_kind != FailureKind.CANCELLED
    ):
        task.fail(reason=reason, by_holder=True)


def describe_lease_loss(task: "Task", *, renewal: bool = False) -> str:
    """Explain a refused claim write using a single read of the fields it compared.

    The row can change between the refusal and this read. Preserve the refusal if
    the row disappeared or the database cannot answer. The runner records this text
    on the attempt, where the dashboard shows the cause of the interruption.
    """
    opening = f"lease lost for task {task.pk}:"
    expected = claim_fields(task, renewal=renewal)
    try:
        current = type(task).objects.filter(pk=task.pk).values(*{"status", *expected}).first()
    except Exception as exc:
        logger.warning("Could not read back task %s's reclaimer", task.pk, exc_info=True)
        return f"{opening} the reclaimer could not be read back ({type(exc).__name__})"
    if current is None:
        return f"{opening} the row no longer exists"
    changed = [field for field, value in expected.items() if current[field] != value]
    if not changed:
        return f"{opening} the row now matches the original claim. The intervening change is unknown"
    status, owner = current["status"], current["claimed_by"]
    if status in task.Status.terminal():
        reason = f"the row is already {status}"
    elif status == task.Status.PENDING:
        reason = "the row is pending again, consistent with an in-process requeue"
    elif owner != task.claimed_by:
        reason = f"re-claimed by a competing worker ({owner!r})"
    elif "claimed_by_session" in changed:
        reason = f"worker {owner!r} has a different session"
    else:
        reason = f"worker {owner!r} has a new claim, consistent with an in-process reclaim"
    return f"{opening} {reason} — changed fields: {', '.join(changed)}"
