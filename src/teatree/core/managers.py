from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Protocol, Self, Unpack, cast

from django.apps import apps
from django.db import IntegrityError, models, transaction
from django.db.models import F, Min, Q
from django.utils import timezone

from teatree.core.admission.generation_admission import reopen_own_stranded_drain
from teatree.core.loop_lease_liveness import OwnershipStatus
from teatree.core.loop_lease_manager import (
    PER_LOOP_OWNER_PREFIX,
    T3_MASTER_SLOT,
    LoopLeaseManager,
    LoopLeaseQuerySet,
    is_per_loop_owner_slot,
    per_loop_owner_slot,
)
from teatree.core.managers_admission import (
    ADMITTED_INFLIGHT_WINDOW,
    _cheap_phase_q,
    _lane_occupancy_q,
    _lane_under_ceiling,
    _rearm_parked_behind_rows,
    _unseated_q,
    lane_membership_q,
    waiting_for_admission_rows,
)
from teatree.core.managers_inbound import IncomingEventQuerySet, ReplyDispatchQuerySet
from teatree.core.managers_issue_match import TicketCreateFields, matching_issue_q
from teatree.core.managers_overlay import for_overlay as _for_overlay
from teatree.core.managers_overlay import overlay_scope_q
from teatree.core.managers_phase_cadence import in_flight_for_phase as _in_flight_for_phase
from teatree.core.managers_phase_cadence import last_run_at_for_phase as _last_run_at_for_phase
from teatree.core.managers_session import SessionQuerySet
from teatree.core.managers_task_claim import (
    ClaimCandidate,
    ClaimOrder,
    SeatGate,
    TaskClaim,
    _claimable_now_q,
    claim_admission_block_reason,
    claim_window,
    task_admission_refusal,
)
from teatree.core.managers_task_sweeps import reap_stale_claims as _reap_stale_claims
from teatree.core.managers_task_sweeps import reclaim_orphaned_claims as _reclaim_orphaned_claims
from teatree.core.managers_task_sweeps import replay_orphaned_transitions as _replay_orphaned_transitions
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import CheapClass, PhaseCost, phase_spellings
from teatree.core.modelkit.task_status import TaskStatus
from teatree.core.modelkit.worktree_state import WorktreeState
from teatree.core.session_handover_manager import SessionHandoverManager, SessionHandoverQuerySet
from teatree.utils.env import RUN_TASK_ENV, getenv

__all__ = [
    "PER_LOOP_OWNER_PREFIX",
    "T3_MASTER_SLOT",
    "ClaimOrder",
    "IncomingEventManager",
    "LoopLeaseManager",
    "LoopLeaseQuerySet",
    "OwnershipStatus",
    "ReplyDispatchManager",
    "SessionHandoverManager",
    "SessionHandoverQuerySet",
    "SessionManager",
    "TaskManager",
    "TicketManager",
    "WorktreeManager",
    "is_per_loop_owner_slot",
    "overlay_scope_q",
    "per_loop_owner_slot",
]


class _TicketStates(Protocol):
    @classmethod
    def in_flight_excluded_states(cls) -> frozenset[str]: ...

    settled_states: ClassVar[Callable[[], frozenset[str]]]


class _TicketFindability(Protocol):
    def is_admissible(self) -> bool: ...

    def work_placed_elsewhere(self) -> bool: ...

    def owes_no_work(self) -> bool: ...


class _CheckoutRow(Protocol):
    @property
    def worktree_path(self) -> str: ...


class _ClaimedTask(ClaimCandidate, Protocol):
    def observe_transition(self, kind: str) -> None: ...


class TicketQuerySet[Row: models.Model](models.QuerySet[Row]):
    def for_overlay(self, overlay: str | None = None) -> Self:
        return _for_overlay(self, overlay)

    def resolve(self, ref: str) -> Row:
        """Resolve a ticket from a pk, an issue number, an issue URL, or a repo key.

        Accepts a numeric pk (``"314"`` — direct DB lookup), a full issue URL
        (``"https://gitlab.com/group/repo/-/issues/466"`` — exact match on
        ``issue_url``), a bare issue number when no pk exists (``"466"`` —
        matches an ``issue_url`` ending in ``/466`` *or* one stored as the
        bare string ``"466"``), or the collision-free repo-namespaced
        key (``"owner/repo#466"`` — exact match on ``repo_namespaced_key``).
        The bare-number fallback stays ambiguous by construction (a
        digit alone carries no repo information) — pass the repo-namespaced
        key or the full URL when two repos share an issue number. Shared by
        ``pr create`` and ``lifecycle visit-phase`` so both accept the same
        identifier set — callers naturally pass the forge issue number
        and must not silently hit ``DoesNotExist``.
        """
        if ref.isdigit():
            try:
                return self.get(pk=int(ref))
            except self.model.DoesNotExist:
                # No such pk — fall back to issue_url. Match either a forge
                # URL ending in /<ref> or a bare-number issue_url stored as
                # just the issue number, keeping the match exact.
                ticket = self.filter(Q(issue_url__endswith=f"/{ref}") | Q(issue_url=ref)).first()
                if ticket is not None:
                    return ticket
                raise
        keyed = self.filter(repo_namespaced_key=ref).first()
        if keyed is not None:
            return keyed
        ticket = self.filter(issue_url=ref).first()
        if ticket is None:
            msg = f"No ticket matching {ref!r} (looked up by pk, issue_url, and repo_namespaced_key)"
            raise self.model.DoesNotExist(msg)
        return ticket

    def matching_issue(self, issue_url: str) -> Self:
        # Tickets that ARE the given issue — the issue-URL alias-collapse predicate
        # lives in :func:`~teatree.core.managers_issue_match.matching_issue_q`.
        return self.filter(matching_issue_q(issue_url))

    def get_or_create_for_issue(self, issue_url: str, **fields: Unpack[TicketCreateFields]) -> tuple[Row, bool]:
        """``get_or_create`` keyed on the issue, so a sibling URL spelling finds the ticket stored under another."""
        existing = self.matching_issue(issue_url).order_by("pk").first()
        if existing is not None:
            return existing, False
        try:
            with transaction.atomic():
                return self.create(issue_url=issue_url, **fields), True
        except IntegrityError:
            winner = self.matching_issue(issue_url).order_by("pk").first()
            if winner is None:
                raise
            return winner, False

    def in_flight(self, overlay: str | None = None) -> Self:
        ticket_model = cast("type[_TicketStates]", apps.get_model("core", "Ticket"))

        return (
            self.for_overlay(overlay)
            .exclude(state__in=ticket_model.in_flight_excluded_states())
            .filter(Q(extra__tracker_status__isnull=True) | ~Q(extra__tracker_status="Done"))
            .order_by("pk")
        )

    def unfindable(self, overlay: str | None = None) -> list[Row]:
        """Non-terminal rows no forge query can reach, oldest lane first."""
        ticket_model = cast("type[_TicketStates]", self.model)
        rows = (
            self.for_overlay(overlay)
            .exclude(state__in=ticket_model.settled_states())
            .annotate(oldest_task=Min("tasks__created_at"))
            .order_by(F("oldest_task").asc(nulls_first=True), "pk")
        )
        result: list[Row] = []
        for row in rows:
            ticket = cast("_TicketFindability", row)
            if not (ticket.is_admissible() or ticket.work_placed_elsewhere() or ticket.owes_no_work()):
                result.append(row)
        return result


class WorktreeQuerySet[Row: models.Model](models.QuerySet[Row]):
    def sharing_checkout(
        self,
        path: str | Path,
        *,
        ticket_id: int | None = None,
        path_matches: Callable[[str, str | Path], bool],
    ) -> list[Row]:
        rows = self.select_related("ticket")
        if ticket_id is not None:
            rows = rows.exclude(ticket_id=ticket_id)
        return [
            row for row in rows if (stored := cast("_CheckoutRow", row).worktree_path) and path_matches(stored, path)
        ]

    def runtime_peers(self, worktree: Row) -> list[Row]:
        return list(self.exclude(pk=worktree.pk).select_related("ticket"))

    def for_overlay(self, overlay: str | None = None) -> Self:
        return _for_overlay(self, overlay)

    def for_ticket(self, ticket: models.Model) -> Self:
        return self.filter(ticket=ticket)

    def active(self, overlay: str | None = None) -> Self:
        """Worktrees whose ticket is still in flight (not delivered, review-posted, or ignored).

        Matches the worktrees panel one-to-one so the KPI count and table size agree.
        """
        ticket_model = cast("type[_TicketStates]", apps.get_model("core", "Ticket"))

        return (
            self.for_overlay(overlay).exclude(ticket__state__in=ticket_model.in_flight_excluded_states()).order_by("pk")
        )

    def stamp_e2e_run(self, ticket_pk: int, *, now: datetime | None = None) -> int:
        """Stamp ``last_e2e_run`` on the running worktrees of *ticket_pk*.

        Called by ``lifecycle record-e2e-run`` so the idle-stack reaper KEEPS a
        stack that an E2E/evidence run just touched (the live target of in-flight
        work). Scoped to ``services_up``/``ready`` rows — a dormant worktree holds
        no stack, so there is nothing for the reaper to preserve. Returns the
        number of rows stamped.
        """
        return self.filter(
            ticket_id=ticket_pk,
            state__in=[WorktreeState.SERVICES_UP, WorktreeState.READY],
        ).update(last_e2e_run=now or timezone.now())


class TaskQuerySet[Row: models.Model](models.QuerySet[Row]):
    def status_counts(self, statuses: Iterable[str] | None = None) -> dict[str, int]:
        """One grouped read, so the counts describe the same instant; a status with no row counts 0."""
        wanted = [str(status) for status in (statuses if statuses is not None else TaskStatus.values)]
        counts = dict.fromkeys(wanted, 0)
        for row in self.filter(status__in=wanted).values("status").annotate(total=models.Count("pk")):
            counts[row["status"]] = row["total"]
        return counts

    def for_overlay(self, overlay: str | None = None) -> Self:
        """Tasks scoped to an overlay through the ticket OR the session.

        A ``Task`` has no overlay column of its own — its overlay is the
        ticket's or the session's, so the scope clause spans both relations
        and requires an exact overlay attribution. An empty ``overlay`` returns
        every task. Delegates to :func:`overlay_scope_q`, the single source of
        truth for the Task overlay clause, shared with ``claimable``
        (the loop claim) and the MCP ``loop_stats`` read.
        """
        return self.filter(overlay_scope_q(overlay))

    def for_claude_session(self, claude_session_id: str) -> Self:
        """Tasks whose session is the given Claude session, newest first.

        Scopes the task list to the work persisted under one Claude session:
        ``Session.agent_id`` holds the Claude session UUID (set by Claude Code),
        so the join is ``task.session.agent_id == claude_session_id``. An empty
        id matches nothing — an anonymous caller has no session-scoped list.
        """
        if not claude_session_id:
            return self.none()
        return self.filter(session__agent_id=claude_session_id).order_by("-pk")

    def completed_in_phase(self, phase: str) -> Self:
        """Completed tasks whose phase normalizes to ``phase``.

        Matches any accepted spelling (short verb or gerund) — the FSM
        ``review()`` / ``mark_reviewed_externally()`` conditions must see
        a short-verb ``review`` task the same as a canonical
        ``reviewing`` one, mirroring the ``normalize_phase`` contract the
        rest of the system honours.
        """
        return self.filter(phase__in=phase_spellings(phase), status=TaskStatus.COMPLETED)

    def pending_in_phase(self, phase: str) -> Self:
        """Non-terminal tasks whose phase normalizes to ``phase``.

        The consume-side mirror of ``completed_in_phase``:
        ``_consume_pending_phase_tasks`` must match a short-verb
        ``review`` task the same as a canonical ``reviewing`` one, so a
        direct-CLI path does not orphan a short-verb PENDING/CLAIMED task
        as a zombie session. Same SSOT (``phase_spellings``), opposite
        status set.
        """
        return self.filter(
            phase__in=phase_spellings(phase),
            status__in=TaskStatus.active(),
        )

    def not_auto_review_armed(self) -> Self:
        """Tasks the auto-review dispatch did NOT arm — the stray/armed discriminator.

        Reaping an armed task costs its PR a full dispatch deadline: the claim is
        keyed per ``(slug, pr_id, head_sha)``, so nothing re-arms that head until
        the deadline passes and the next sweep reclaims it. Bounded, not
        permanent — but still a wasted cycle, so an armed task stays off the
        reaper's list.
        """
        return self.filter(auto_review_dispatches__isnull=True)

    def in_flight_for_phase(self, overlay: str, phase: str) -> Self:
        """Pending/claimed tasks for one overlay+phase — the dedupe lock (SSOT).

        Read by the periodic cadence scanners AND by the phase-task mint itself
        (``Ticket._schedule_phase_task``), so the one lock the codebase
        documents is consulted at the write rather than restated per caller.
        Matches every accepted spelling of *phase* via ``phase_spellings``, the
        same SSOT ``pending_in_phase`` reads.
        """
        return _in_flight_for_phase(self, overlay, phase_spellings(phase))

    def last_run_at_for_phase(
        self, overlay: str, phase: str, *, statuses: frozenset[str] | None = None
    ) -> datetime | None:
        """Most recent ``Session.started_at`` for an overlay+phase task, or ``None`` — the cadence clock."""
        return _last_run_at_for_phase(self, overlay, phase, statuses=statuses)

    def claimable(self, overlay: str | None = None) -> Self:
        """The tasks a worker may claim right now — the ONE claim candidate set.

        Drain gate (rolling deploy): a quiescing worker sees NO claimable work, so
        the claim commands admit zero new tasks during the deploy window. Orthogonal
        to the supervisor's stop condition — in-flight leases keep renewing.
        """
        if claim_admission_block_reason():
            return self.none()
        now = timezone.now()
        qs = (
            self.filter(status__in=TaskStatus.active())
            .filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now))
            .filter(_claimable_now_q(now))
            .order_by("pk")
        )
        if overlay:
            qs = qs.for_overlay(overlay)
        return TaskClaim.without_waiting_ticket(qs)

    def claim_next_pending(
        self,
        *,
        claimed_by: str,
        claimed_by_session: str = "",
        lease_seconds: int = 300,
        extra_filter: "Q | None" = None,
        ordering: "ClaimOrder | None" = None,
    ) -> Row | None:
        """Atomically claim the oldest PENDING task.

        The claim is the dispatch boundary: callers spawn a sub-agent only for the
        returned task, so a second concurrent loop tick cannot double-dispatch a task
        the first already took.

        Atomicity comes from a single conditional ``UPDATE ... WHERE status='pending' AND pk=<oldest>``, not a
        row lock: the row's status is the compare-and-swap token. Exactly one writer's UPDATE matches
        (``rowcount == 1``); the loser's ``WHERE status='pending'`` no longer holds so it updates 0 rows and
        returns ``None``. ``extra_filter`` (a ``Q``) narrows the candidate set (e.g. dispatchable-only) so the
        command and the manager share ONE audited claim path. ``claimed_by_session`` attributes the claim to the
        worker session that took it, orthogonal to the role-label ``claimed_by``; it rides the SET clause only
        and never the CAS WHERE predicate, so the claim semantics are the same with or without it. ``ordering``
        (a :class:`ClaimOrder`) lets a caller pick the claim order (admission priority: a queued TODO/followup
        before a new-ticket auto-start). ``None`` (the default) is due first, then oldest ``pk``; an ordering
        ranks due work itself. A candidate the relevance rule rejects is retired (bounded) before it books a
        seat, and passed over. Returns the claimed task, or ``None`` when nothing is claimable.
        """
        # Two admission gates, both admitting NO new task: the drain gate (a rolling
        # deploy is quiescing this worker) and the deploy-order gate (the control
        # DB lags the running code). The CAS never fires, so claimed ≡ spawned stays true,
        # and in-flight CLAIMED leases (which renew via ``renew_lease``, not this path)
        # are untouched by either.
        reopen_own_stranded_drain()
        if claim_admission_block_reason():
            return None
        now = timezone.now()
        candidates = self.filter(status=TaskStatus.PENDING).filter(_claimable_now_q(now))
        if extra_filter is not None:
            candidates = candidates.filter(extra_filter)
        ordering = ordering or ClaimOrder.due_first()
        candidates = candidates.annotate(**ordering.annotations)
        no_seat = SeatGate.open()
        with claim_window() as window:
            if window.refusal:
                return None
            due = TaskClaim.without_waiting_ticket(candidates, now).order_by(*ordering.order_by)
            oldest_pk = cast(
                "int | None",
                get_resolver("first_relevant_pk")(due, refusal=task_admission_refusal, at="claim"),
            )
            if oldest_pk is None:
                return None
            task = TaskClaim(claimed_by, claimed_by_session, lease_seconds).write(
                self.filter(status=TaskStatus.PENDING), oldest_pk, now, pass_waiting=True
            )
            if task is None:
                return None
            claimed = cast("_ClaimedTask", task)
            if window.quiesce_landed() or no_seat(claimed):
                transaction.set_rollback(True)
                return None
        claimed.observe_transition("task.claimed")
        return task

    def reclaim_orphaned_claims(self) -> int:
        """Return expired-lease CLAIMED tasks to PENDING — the rescue sweep."""
        return _reclaim_orphaned_claims(self)

    def replay_orphaned_transitions(self) -> int:
        """Replay FSM transitions a mid-transition crash dropped."""
        return _replay_orphaned_transitions(self)

    def reap_stale_claims(self) -> int:
        """Fail CLAIMED tasks whose lease is *still* expired — runs after the rescue sweep."""
        return _reap_stale_claims(self)

    def in_flight_claimed_count(self, dispatchable_filter: "Q") -> int:
        """Count CLAIMED tasks that match the dispatchable phase/role filter.

        The pipelined WIP cap subtracts this from the raw overlay budget so
        the standing total of CLAIMED dispatchable tasks can never exceed the
        cap, regardless of which tick admitted them. A CLAIMED task whose
        lease has expired is excluded — the reaper will reclaim it and it is
        not truly in flight.
        """
        return self.active_claims().filter(dispatchable_filter).count()

    def claimed_agent_count(self) -> int:
        """Live HEADLESS agents in flight — CLAIMED, unexpired-lease, HEADLESS target.

        The single divisor for the per-agent test-worker budget. Counts EVERY live
        headless agent — a registered-phase task AND a free-form one
        (``architectural_review`` etc.). ``dispatchable_q()`` selects only ``(role,
        phase)`` pairs with a registered sub-agent, so counting through it would miss
        the free-form headless agents, and a smaller divisor gives each agent MORE
        pytest workers.
        """
        return self.active_claims().count()

    def cheap_class_occupancy(self, cheap_class: CheapClass) -> int:
        """Occupancy of one bounded cheap class, including recent pending seats."""
        return self.filter(_lane_occupancy_q(timezone.now(), lane=cheap_class)).count()

    def expensive_lane_occupancy(self) -> int:
        """How much of the box the EXPENSIVE class holds — what the coding ceiling is measured against.

        Deliberately not :meth:`claimed_agent_count`, which counts every live agent whatever
        its class: measured against that number the coding ceiling would refuse coding work
        because reviews are running — the reviews that exist to retire it. Same seat-aware
        shape as its cheap twin, for the same reason:
        a burst of ``post_save`` admissions is still PENDING, so a count of CLAIMED rows
        alone cannot see the seats it just handed out.
        """
        return self.filter(_lane_occupancy_q(timezone.now(), lane=PhaseCost.EXPENSIVE)).count()

    def in_lane(self, lane: PhaseCost | CheapClass) -> Self:
        return self.filter(lane_membership_q(lane))

    def lane_occupancy(self, lane: PhaseCost) -> int:
        return self.filter(_lane_occupancy_q(timezone.now(), lane=lane)).count()

    def cheap_lane_seats_released(self) -> int:
        """Cheap rows the seat window took back while they were still unclaimed.

        The number an operator cannot otherwise see: releasing an unclaimed seat keeps a
        dead runner from wedging the lane shut, but it fires precisely when the runner
        backlog outruns :data:`ADMITTED_INFLIGHT_WINDOW` — a saturated box — and the
        re-admission that follows drifts the live agent count above the ceiling. Non-zero
        means the bound is soft right now.
        """
        now = timezone.now()
        return self.filter(
            _cheap_phase_q(),
            _claimable_now_q(now),
            status=TaskStatus.PENDING,
            admitted_at__lte=now - ADMITTED_INFLIGHT_WINDOW,
        ).count()

    def record_admission(
        self,
        task_pk: int,
        *,
        cheap_class: CheapClass | None,
        lane_ceiling: int | None = None,
        class_ceiling: int | None = None,
        lane: PhaseCost | None = None,
    ) -> bool:
        """Take *task_pk*'s seat — ``True`` when this call got it.

         Both bounds are arbitrated INSIDE this write, not between the caller's probe and it:
        a probe is stale the moment it returns, so two processes reaching a chokepoint
         in one window each saw room and each admitted. Re-checking occupancy in the ``WHERE``
         makes the loser match no row and be refused. ``lane_ceiling`` bounds the row's lane —
         the whole cheap lane for a cheap row, the answering class for an answering row — and
         ``class_ceiling`` its cheap class; ``None`` lifts that bound. ``lane`` names the row's
         lane when it is not derivable from ``cheap_class``.

         A row holding a live seat (a duplicate dispatch) or a future ``not_before`` (a hold) is refused too.

         A queryset ``UPDATE`` rather than ``instance.save()``: the ``post_save`` auto-enqueue is
         itself a ``post_save`` receiver, so saving the instance from inside it would re-enter the
         receiver, and the stamp must not be able to re-arm the dispatch it is recording.
        """
        now = timezone.now()
        seat = self.filter(_claimable_now_q(now), _unseated_q(now), pk=task_pk)
        if lane_ceiling is not None:
            cost = lane or (PhaseCost.CHEAP if cheap_class is not None else PhaseCost.EXPENSIVE)
            seat = seat.filter(_lane_under_ceiling(now, lane_ceiling, lane=cost))
        if cheap_class is not None and class_ceiling is not None:
            seat = seat.filter(_lane_under_ceiling(now, class_ceiling, lane=cheap_class))
        return TaskClaim.book(seat, task_pk, now)

    def waiting_for_admission(self) -> Self:
        """PENDING rows due now, holding no seat, behind no held checkout — what both headless chokepoints may admit.

        ``_claimable_now_q`` keeps a usage-window-parked row out until its window re-arms.
        """
        return waiting_for_admission_rows(self, timezone.now())

    def rearm_parked_behind(self, *, holder: str, holder_session: str) -> int:
        return _rearm_parked_behind_rows(self, timezone.now(), holder=holder, holder_session=holder_session)

    def active_claims(self) -> Self:
        """Tasks CLAIMED with a still-live lease — the in-flight set (SSOT).

        A live CLAIMED lease means a worker / sub-agent is actively driving a unit
        of loop work right now; an expired lease is not in-flight (the worker is
        gone; the reaper / reclaimer will sweep it). ``t3 worker drain`` narrows
        it to the claims a run is driving, since an operator's in-session claim is
        executed outside the worker and never checkpoints.
        """
        now = timezone.now()
        return self.filter(status=TaskStatus.CLAIMED, lease_expires_at__gt=now)

    def without_kept_claims(self) -> Self:
        """Drop terminal rows whose third-party fail kept a still-leased claim — the holder may be live."""
        terminal, now = TaskStatus.terminal(), timezone.now()
        return self.exclude(status__in=terminal, claimed_by__gt="", lease_expires_at__gt=now)


TicketManager = models.Manager.from_queryset(TicketQuerySet)
WorktreeManager = models.Manager.from_queryset(WorktreeQuerySet)
SessionManager = models.Manager.from_queryset(SessionQuerySet)


class TaskTableManager[Row: models.Model](models.Manager[Row]):
    def task_of_this_run(self) -> Row | None:
        """The task a run acts for, named by the environment the worker set for it, so the run cannot choose another."""
        task_id = getenv(RUN_TASK_ENV)
        return self.select_related("ticket").filter(pk=int(task_id)).first() if task_id.isdecimal() else None

    @staticmethod
    def unresolved_run_task(task: Row | None) -> str:
        """The refusal when the worker named a run task and *task*, its lookup, found none: that run acts for nobody."""
        task_id = getenv(RUN_TASK_ENV)
        return f"{RUN_TASK_ENV}={task_id} names no run task" if task_id and task is None else ""


TaskManager = TaskTableManager.from_queryset(TaskQuerySet)
IncomingEventManager = models.Manager.from_queryset(IncomingEventQuerySet)
ReplyDispatchManager = models.Manager.from_queryset(ReplyDispatchQuerySet)
