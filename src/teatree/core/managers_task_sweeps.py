"""Orphan- and stale-claim recovery sweeps — the boot/tick ``run_boot_sweeps`` family.

Split out of :mod:`teatree.core.managers` (which holds the ticket / worktree / task
lifecycle queries) because these three are one concern with one ordering contract:
what to do about work whose worker vanished. They run as a sequence, rescue before
fail — :func:`reclaim_orphaned_claims` returns a recoverable orphan to the queue,
:func:`replay_orphaned_transitions` re-fires a transition a mid-transition crash
dropped, and :func:`reap_stale_claims` terminally fails only what the first could not
rescue. Reading them together is what makes that ordering legible; the surrounding
"where is this unit of work" queries do not participate in it.

Each takes the ``TaskQuerySet`` as its first argument and
:class:`~teatree.core.managers.TaskQuerySet` delegates to it, so every call site and
the public queryset API are unchanged.
"""

import logging
import time
from collections import deque
from contextlib import ExitStack
from typing import TYPE_CHECKING, Protocol, cast

from django.apps import apps
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import JSONObject
from django.utils import timezone

from teatree.core.claim_liveness import (
    OWNER_COLUMNS,
    RELEASED_CLAIM,
    ClaimIdentity,
    ClaimOwner,
    executing_owner_reason,
    owner_is_executing,
)
from teatree.core.managers_task_claim import redispatch_window
from teatree.core.modelkit.git_observations import (
    GIT_OBSERVATIONS_KEY,
    GitObservations,
    WorktreeProbeUnverifiableError,
    checkout_reads,
)
from teatree.core.modelkit.task_failure_taxonomy import LEASE_EXPIRED_PREFIX, FailureKind
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.repair_loop import IterationStalled, MaxIterationsExceeded, ReofferBudgetExceeded, RepairHalt
from teatree.utils.git_replay import GitFactMissingError, rolled_back_unless_answered

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from contextlib import AbstractContextManager
    from datetime import datetime

    from django.db import models

__all__ = [
    "displaced_generation_claim_q",
    "reap_stale_claims",
    "reclaim_orphaned_claims",
    "replay_orphaned_transitions",
]

logger = logging.getLogger(__name__)

#: One write transaction of the replay closes after this long or this many tickets, whatever the backlog.
REPLAY_BATCH_SECONDS = 1.0
REPLAY_BATCH_TICKETS = 50
#: Git reads of one pass, made with no transaction open; a ticket not reached waits for the next pass.
REPLAY_GIT_SECONDS = 3.0
#: Kept heads and commits not found read again per pass, oldest first, so a moved head is seen within a few passes.
REPLAY_REFRESHED_HEADS = 8
_REPLAY_ROUNDS = 3


def _lease_expired_reason(claimed_by: str) -> str:
    """The named reason a lease-reaped task records."""
    holder = claimed_by or "an unidentified worker"
    return f"{LEASE_EXPIRED_PREFIX}lease held by {holder} expired without a heartbeat and was reaped"


def _retired_generation_reason(generation: str, refusal: RepairHalt | None) -> str:
    reason = refusal.reason if refusal else "no re-offer sweep ran first"
    held = f"the worker generation {generation[:7]} that held this claim was retired by a deploy"
    return f"{LEASE_EXPIRED_PREFIX}{held} and was not re-offered: {reason}"


class _RequeueCandidate(Protocol):
    def check_requeue_allowed(self, *, displaced: bool) -> None: ...


def _requeue_refusal(task: _RequeueCandidate, *, displaced: bool) -> RepairHalt | None:
    """Why the repair budget refuses to re-queue *task*, or ``None`` when it allows it; reads only, writes nothing."""
    try:
        task.check_requeue_allowed(displaced=displaced)
    except (MaxIterationsExceeded, IterationStalled, ReofferBudgetExceeded) as exc:
        return exc.halt
    return None


def displaced_generation_claim_q() -> Q:
    """A driven claim of a worker generation that no longer runs: its owner is gone, so its lease need not lapse first.

    An in-session claim never sets the drive marker, so an operator's claim survives a deploy.
    """
    generation_model = apps.get_model("core", "WorkerGeneration")
    gone = generation_model.objects.filter(
        state__in=[generation_model.State.RETIRED, generation_model.State.FAILED]
    ).values("sha")
    return Q(owner_driving_since__isnull=False, claimed_generation__in=gone)


def _displaced_pks(qs: "models.QuerySet", pks: list[int]) -> set[int]:
    return set(qs.filter(displaced_generation_claim_q(), pk__in=pks).values_list("pk", flat=True))


def _orphaned_claim_q(now: "datetime") -> Q:
    """A lapsed lease, a claim of a retired generation, or a claim no claim path writes: no owner, session or lease."""
    blank = Q(lease_expires_at__isnull=True, claimed_at__isnull=True, claimed_by="", claimed_by_session="")
    return Q(lease_expires_at__lt=now) | displaced_generation_claim_q() | blank


def reclaim_orphaned_claims(qs: "models.QuerySet") -> int:
    """Return expired-lease, retired-generation or blank-claim CLAIMED tasks to PENDING. Returns the count.

    A run that ends mid-task stops heartbeating and its lease expires. :func:`reap_stale_claims` would fail that row,
    which only a manual ``reopen()`` lifts; returned to PENDING, it is picked up again by the next tick.

    Same backend-agnostic compare-and-swap as ``claim_next_pending`` /
    :func:`reap_stale_claims`: a single conditional ``UPDATE ... WHERE
    status=CLAIMED AND lease_expires_at < now`` where the expiry
    predicate is the CAS token, re-evaluated atomically at write time.
    A lease renewed by a still-live owner between any read and the
    write moves ``lease_expires_at`` past ``now``, the ``WHERE`` no
    longer matches, and the healthy claim is left with its owner —
    never yanked away. Exactly one of N concurrent ticks updates the row
    and the losers update 0 rows. Runs *before* :func:`reap_stale_claims`
    in the tick so a recoverable orphan is taken over, not failed.

    The re-queue is the repair-loop's retry chokepoint, so the
    per-phase iteration budget and stall detector are enforced here. A row
    whose ticket-phase has hit the configured iteration cap, or has stalled
    on two consecutive identical failures (which also escalates to the user),
    is dropped from the re-queue set and held CLAIMED — so a doomed phase
    neither re-runs nor burns more attempts on the identical failure.

    A lapsed lease is evidence about the LEASE, not about the process. A row whose
    owner process is still executing it (a memory-thrashed event loop that stalled past its
    900s lease) is held with its owner instead — re-queuing it strands a run that is still
    producing work and hands a second agent the same worktree.

    The hold of a retired generation's run on its checkout lapses here too; a lapsed lease alone proves no end of a run.

    Each re-queue also stamps the row's ``reclaim_count``, which is what bounds
    the re-offer loop when the attempt ledger those two budgets read never
    advances (:func:`~teatree.core.repair_loop.reoffer_verdict`).
    """
    now = timezone.now()
    with transaction.atomic():
        candidate_pks = list(qs.filter(_orphaned_claim_q(now), status=TaskStatus.CLAIMED).values_list("pk", flat=True))
        requeueable = _requeueable_within_budget(qs, candidate_pks, now=now)
        if not requeueable:
            return 0
        ended = [f"task:{pk}" for pk in _displaced_pks(qs, requeueable)]
        apps.get_model("core", "Worktree").objects.filter(occupied_by__in=ended).update(occupancy_expires_at=now)
        released = {
            **RELEASED_CLAIM,
            "orphaned_claim": JSONObject(**{name: F(name) for name in ClaimIdentity.__required_keys__}),
        }
        return qs.filter(_orphaned_claim_q(now), pk__in=requeueable, status=TaskStatus.CLAIMED).update(
            status=TaskStatus.PENDING, **released, reclaim_count=F("reclaim_count") + 1
        )


def _requeueable_within_budget(qs: "models.QuerySet", candidate_pks: list[int], *, now: "datetime") -> list[int]:
    """Filter *candidate_pks* to those whose ticket-phase may still re-queue.

    Consults the repair-loop budget per row: a phase at its iteration cap
    (:class:`~teatree.core.repair_loop.MaxIterationsExceeded`), stalled on
    two identical failures (:class:`~teatree.core.repair_loop.IterationStalled`),
    or out of the row's own re-offer budget
    (:class:`~teatree.core.repair_loop.ReofferBudgetExceeded`) is dropped from the
    re-queue set. All three escalate to the user, except that a claim of a retired
    generation skips the iteration cap: the deploy cut it, not the work. So is a row
    whose owner process is still executing it — the only evidence that
    WITHHOLDS the sweep, never one that widens it.
    """
    allowed: list[int] = []
    displaced = _displaced_pks(qs, candidate_pks)
    for task in qs.filter(pk__in=candidate_pks).select_related("ticket", "session"):
        owner = ClaimOwner.of(task)
        if owner_is_executing(owner, task.pk, now=now):
            logger.info("reclaim skip task=%s ticket=%s: %s", task.pk, task.ticket_id, executing_owner_reason(owner))
            continue
        if refusal := _requeue_refusal(task, displaced=task.pk in displaced):
            logger.warning("reclaim skip task=%s ticket=%s: %s", task.pk, task.ticket_id, refusal.notice)
            continue
        allowed.append(task.pk)
    return allowed


def replay_orphaned_transitions(qs: "models.QuerySet") -> int:
    """Replay FSM transitions a mid-transition crash dropped. Returns the count.

    ``Task.complete`` does the task ``save()`` then the FSM transition in
    ``_advance_ticket``. ``complete`` is one ``transaction.atomic``, but a row completed
    through an un-wrapped seam can be left COMPLETED while its ticket is still on the
    old state. Lease expiry can't rescue it: the task is COMPLETED, not CLAIMED, so
    neither :func:`reclaim_orphaned_claims` nor :func:`reap_stale_claims` ever sees it
    and the loop silently stalls forever on the half-advanced ticket.

    This is the boot/tick recovery sweep — sibling of
    :func:`reclaim_orphaned_claims`, run from the same hook. For each
    ticket it considers the latest COMPLETED task whose phase can advance a ticket, skipping it when a later
    backward edge moved the ticket over that task. Otherwise it replays
    the *same* idempotent ``Task._apply_phase_transition`` the live
    ``complete`` path uses — there is no parallel transition
    mechanism. Idempotency and gate-integrity come for free from that
    shared path: every transition is guarded by both the phase *and*
    the required ``ticket.state``, so an already-advanced ticket
    no-ops and a ticket can never be teleported past a lifecycle gate
    it did not earn (a COMPLETED ``shipping`` task on a ``work_started``
    ticket finds no matching guard). The shared path also enforces
    the needs-user-input hold: a task the agent could not
    finish (its last attempt returned ``needs_user_input``) was held
    by ``_advance_ticket`` with an interactive followup scheduled —
    the sweep must not force-advance it past that phase, and does not,
    because ``_apply_phase_transition`` itself no-ops for a held task.
    A self-review HOLD is held the same way: the ticket stays TESTED
    and its rework is queued once, never re-minted by a later replay.
    Returns the number of tickets a transition actually fired for.
    """
    return _ReplaySweep(qs).run()


class _ReplayTransitions(Protocol):
    def moved_back_over(self, task: "_ReplayTask", /) -> bool: ...


class _ReplayTicket(Protocol):
    pk: int
    transitions: _ReplayTransitions

    def read_git_before_completing(self, phase: str, *, strict: bool) -> "AbstractContextManager[None]": ...
    def merge_extra(self, *, set_keys: "Mapping[str, dict[str, list[str]]]") -> None: ...


class _ReplayTask(Protocol):
    pk: int
    ticket_id: int
    phase: str
    ticket: _ReplayTicket

    def _apply_phase_transition(self) -> bool: ...


class _ReplayTicketStates(Protocol):
    def marker_release_states(self) -> frozenset[str]: ...


class _ReplaySweep:
    """One pass of the replay: git is read between write transactions, never inside one.

    A transition that asks for a git fact not read yet is rolled back and tried again once the fact is read,
    with no transaction open; one that asks for a git command is tried again inside its phase's read-ahead.
    Facts are kept on the ticket, so a later pass re-reads only the oldest that can change.
    """

    def __init__(self, qs: "models.QuerySet") -> None:
        self.qs = qs
        self.tasks = apps.get_model("core", "Task")
        self.tickets = apps.get_model("core", "Ticket")
        self.git = GitObservations()
        self.ticket_of: dict[int, int] = {}
        self.keys: dict[int, set[str]] = {}
        self.stored: dict[int, dict[str, list[str]]] = {}
        self.reading_ahead: set[int] = set()
        self.stopped = False

    def run(self) -> int:
        pending = self._latest_advancing_tasks()
        self._load_observations()
        git_closes_at = time.monotonic() + REPLAY_GIT_SECONDS
        replayed = 0
        for _ in range(_REPLAY_ROUNDS):
            fired, pending = self._replay(pending)
            replayed += fired
            if self.stopped:
                break
            self.git.read_missing(now=timezone.now().isoformat(), out_of_time=lambda: time.monotonic() >= git_closes_at)
            pending = [pk for pk in pending if not self.keys[self.ticket_of[pk]] & self.git.missing.keys()]
            if not pending:
                break
        self._store_observations()
        return replayed

    def _completed(self) -> "models.QuerySet":
        # A terminal ticket is excluded: ``mark_reviewed_externally`` accepts its own target state,
        # so leaning on the guard re-fired it for every closed review on every tick.
        return self.qs.filter(status=TaskStatus.COMPLETED).exclude(
            ticket__state__in=cast("_ReplayTicketStates", self.tickets).marker_release_states()
        )

    def _latest_advancing_tasks(self) -> list[int]:
        """Newest COMPLETED task per ticket whose phase can advance it; ``distinct(field)`` is Postgres-only."""
        for task in self._completed().only("pk", "ticket_id", "phase").order_by("-pk").iterator():
            # A card composer or another task with no advance may be newer than the task the ticket waits on.
            if task.ticket_id not in self.keys and task.advances_a_ticket:
                self.keys[task.ticket_id] = set()
                self.ticket_of[task.pk] = task.ticket_id
        return list(self.ticket_of)

    def _replay(self, task_pks: list[int]) -> tuple[int, list[int]]:
        """Replay *task_pks* in short write transactions; returns the count fired and the tasks waiting on git.

        A task that asked for a git command goes back on the queue once, to be replayed inside its read-ahead.
        """
        fired, waiting = 0, []
        queue = deque(task_pks)
        while queue and not self.stopped:
            batch = [queue.popleft() for _ in range(min(len(queue), REPLAY_BATCH_TICKETS))]
            ahead = self.reading_ahead.intersection(batch)
            with ExitStack() as reads:
                reads.enter_context(checkout_reads(strict=True))
                held: set[int] = set()
                ahead_rows = self.tasks.objects.filter(pk__in=ahead).select_related("ticket")
                for task in cast("Iterable[_ReplayTask]", ahead_rows):
                    try:
                        reads.enter_context(task.ticket.read_git_before_completing(task.phase, strict=True))
                    except WorktreeProbeUnverifiableError as exc:
                        _log_replay_hold(task, exc)
                        held.add(task.pk)
                ready = [pk for pk in batch if pk not in held]
                if not ready:
                    continue
                fired_now, waiting_now = self._replay_batch(ready, queue)
            asked = [pk for pk in waiting_now if pk in self.reading_ahead and pk not in ahead]
            queue.extendleft(reversed(asked))
            fired += fired_now
            waiting += [pk for pk in waiting_now if pk not in asked]
        return fired, waiting

    def _replay_batch(self, batch: list[int], queue: deque[int]) -> tuple[int, list[int]]:
        fired, waiting = 0, []
        with redispatch_window() as refusal:
            if refusal:
                self.stopped = True
                return fired, waiting
            closes_at = time.monotonic() + REPLAY_BATCH_SECONDS
            tasks = self._still_latest(batch)
            for index, task in enumerate(tasks):
                if index and time.monotonic() >= closes_at:
                    queue.extendleft(later.pk for later in reversed(tasks[index:]))
                    break
                outcome = self._replay_one(task)
                fired += outcome is True
                if outcome is None:
                    waiting.append(task.pk)
        return fired, waiting

    def _still_latest(self, batch: list[int]) -> list[_ReplayTask]:
        """The tasks of *batch* that are still their ticket's newest advancing completion, read in this transaction."""
        latest = {self.ticket_of[pk]: pk for pk in batch}
        newer = self._completed().filter(ticket_id__in=latest, pk__gt=min(batch))
        overtaken = {
            task.ticket_id
            for task in newer.only("pk", "ticket_id", "phase")
            if task.pk > latest[task.ticket_id] and task.advances_a_ticket
        }
        tasks = self._completed().filter(pk__in=batch).select_related("ticket").order_by("-pk")
        return [task for task in tasks if task.ticket_id not in overtaken]

    def _replay_one(self, task: _ReplayTask) -> bool | None:
        """Whether the transition fired; ``None`` when it waits on a git fact, with nothing written."""
        from django_fsm import TransitionNotAllowed

        self.git.runs_commands = task.pk in self.reading_ahead
        try:
            with transaction.atomic(), rolled_back_unless_answered(self.git):
                moved_back = task.ticket.transitions.moved_back_over(task)
                fired = not moved_back and task._apply_phase_transition()  # noqa: SLF001  # the shared single transition path
        except GitFactMissingError:
            return None
        except (TransitionNotAllowed, ValueError, WorktreeProbeUnverifiableError) as exc:
            _log_replay_hold(task, exc)
            return False
        finally:
            self.keys[task.ticket_id] |= self.git.used
            if self.git.asked_a_command:
                self.reading_ahead.add(task.pk)
        if self.git.missed:
            return None
        if moved_back:
            logger.info("replay skip task=%s ticket=%s: moved back over", task.pk, task.ticket_id)
        return fired

    def _load_observations(self) -> None:
        kept = self.tickets.objects.filter(extra__has_key=GIT_OBSERVATIONS_KEY).values_list("pk", "extra")
        for ticket_pk, extra in kept:
            if ticket_pk not in self.keys:
                continue
            self.stored[ticket_pk] = extra[GIT_OBSERVATIONS_KEY]
            for key, (value, read_at) in self.stored[ticket_pk].items():
                self.git.values[key] = value
                self.git.read_at[key] = read_at
        self.git.expire_oldest_changing(REPLAY_REFRESHED_HEADS)

    def _store_observations(self) -> None:
        """Keep on each replayed ticket the facts its replay used, so the next pass starts from them."""
        changed: dict[int, dict[str, list[str]]] = {}
        for ticket_pk, keys in self.keys.items():
            known = {
                key: [self.git.values[key], self.git.read_at[key]] for key in sorted(keys & self.git.values.keys())
            }
            if (keys or ticket_pk in self.stored) and known != self.stored.get(ticket_pk, {}):
                changed[ticket_pk] = known
        ticket_pks = list(changed)
        while ticket_pks and not self.stopped:
            batch, ticket_pks = ticket_pks[:REPLAY_BATCH_TICKETS], ticket_pks[REPLAY_BATCH_TICKETS:]
            with redispatch_window() as refusal:
                if refusal:
                    return
                tickets = self.tickets.objects.filter(pk__in=batch)
                for ticket in cast("Iterable[_ReplayTicket]", tickets):
                    ticket.merge_extra(set_keys={GIT_OBSERVATIONS_KEY: changed[ticket.pk]})


def _log_replay_hold(task: _ReplayTask, error: Exception) -> None:
    logger.warning("replay skip task=%s ticket=%s %s: %s", task.pk, task.ticket_id, type(error).__name__, error)


def reap_stale_claims(qs: "models.QuerySet") -> int:
    """Fail CLAIMED tasks whose lease is *still* expired. Returns the count.

    A scan of ``lease_expires_at < now`` followed by ``task.fail()`` per row would need
    a re-check under a lock. A concurrent ``Task.renew_lease`` (a live worker
    heartbeating its still-valid claim) extends ``lease_expires_at`` after the scan but
    before the unconditional ``fail()`` — the healthy task is spuriously failed. This is
    now the backend-agnostic conditional-UPDATE compare-and-swap: a single ``UPDATE ...
    WHERE status=CLAIMED AND lease_expires_at < now`` where the expiry predicate is the
    CAS token, re-evaluated atomically at write time. A lease renewed between any scan
    and the write moves ``lease_expires_at`` past ``now``, the ``WHERE`` no longer
    matches that row, and it is not reaped. The conditional UPDATE is itself atomic —
    the same shape as ``claim_next_pending`` / ``LoopLease.acquire``.

    The CAS closes the window between the scan and the write, but not the case
    where the lease genuinely lapsed while the owner PROCESS kept running — a stalled
    event loop renews nothing, so the CAS matches and a live agent's row is failed under
    it. A row whose owner is still executing is skipped, so the two sweeps agree: what
    :func:`reclaim_orphaned_claims` declines to re-queue this does not terminally fail.
    """
    attempt_model = apps.get_model("core", "TaskAttempt")

    now = timezone.now()
    reaped = 0
    with transaction.atomic():
        # Per-row rather than one bulk UPDATE, which records no attempt and no reason: a
        # lease reap would look like a genuine failure of the work on the board. The CAS
        # is the write-time predicate, evaluated per row, so only the rows this call
        # actually reaped get a reason. Volume is bounded by however many leases lapsed
        # since the last sweep.
        candidates = list(
            qs.filter(_orphaned_claim_q(now), status=TaskStatus.CLAIMED).values_list(
                "pk",
                "claimed_by",
                "claimed_generation",
                *OWNER_COLUMNS,
            ),
        )
        displaced = {
            task.pk: task
            for task in qs.filter(displaced_generation_claim_q(), pk__in=[row[0] for row in candidates]).select_related(
                "ticket"
            )
        }
        for pk, claimed_by, generation, owner_pid, owner_pid_namespace, owner_driving_since in candidates:
            owner = ClaimOwner(owner_pid, owner_pid_namespace or "", owner_driving_since)
            if owner_is_executing(owner, pk, now=now):
                logger.info("stale-claim reap skip task=%s: %s", pk, executing_owner_reason(owner))
                continue
            reason = (
                _retired_generation_reason(generation, _requeue_refusal(displaced[pk], displaced=True))
                if pk in displaced
                else _lease_expired_reason(claimed_by)
            )
            claimed = qs.filter(_orphaned_claim_q(now), pk=pk, status=TaskStatus.CLAIMED).update(
                status=TaskStatus.FAILED,
                failure_reason=reason,
                failure_kind=FailureKind.LEASE_EXPIRED,
                **RELEASED_CLAIM,
            )
            if not claimed:
                # The lease was renewed between the scan and this write — a live
                # worker still holds it, so it was not reaped and records nothing.
                continue
            reaped += 1
            attempt_model.objects.create(task_id=pk, ended_at=now, exit_code=1, error=reason)
    return reaped
