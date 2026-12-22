"""Durable ledger for issue-implementer dispatches.

When the issue-implementer loop dispatches an issue it records an
:class:`ImplementedIssueMarker` keyed on ``(issue_url, overlay)``. A
re-tick on a live or COMPLETED issue finds the existing row and skips
re-dispatch, while an ABANDONED row (a given-up attempt) is RE-CLAIMED so
an abandoned issue becomes claimable again rather than permanently skipped.
A DECLINED row is an operator's cancellation: terminal like ABANDONED
so the budget self-heals, but never re-claimed. The non-terminal row
count (``in_flight_count``) is the max-concurrent budget the loop checks
before dispatching the next issue.

Mirrors :class:`teatree.core.models.red_mr_fix_attempt.RedMrFixAttempt`
(idempotent ``claim()`` keyed on a natural identity).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, ClassVar, TypedDict, Unpack, cast

from django.apps import apps
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

#: A maintainer applies this label to withhold an issue from the autonomous
#: factory until they have reviewed it. The issue-implementer claim path
#: filters out any open issue carrying it at selection time — never claimed,
#: never dispatched — regardless of which implementer label it also carries.
NEEDS_TRIAGE_LABEL = "needs-triage"

#: How long a non-terminal marker whose ticket is GONE (no ticket exists for
#: its ``issue_url``) may linger before the reconciler abandons it. A dispatch
#: creates its ticket in the same session, so a marker with no ticket after this
#: window is a stranded claim (the dispatch-then-drop class), never a
#: legitimately in-flight one. Terminal-ticket markers are released regardless
#: of age — this grace guards only the ticket-gone branch, and only its
#: ``DISPATCHED`` half: a claim that already reached ``TICKET_CREATED`` is
#: :meth:`ImplementedIssueMarkerManager._hollow`, provable with no grace at all.
_DEFAULT_ORPHAN_GRACE = timedelta(hours=6)

#: How long a non-terminal marker whose ticket EXISTS but has stopped moving may
#: hold its in-flight slot. The ticket-gone grace above cannot see this class:
#: the ticket was created, then every task failed and none was re-queued, so the
#: state freezes short of terminal and the marker is non-terminal forever. Enough
#: of those and the intake budget is permanently exhausted, the
#: intake scanner is never built, and the factory reads enabled while implementing
#: nothing. A live ticket completes or claims a task far more often than daily, so a
#: whole day of no progress AND no active task is a dead attempt, not a slow one.
_DEFAULT_STALL_GRACE = timedelta(hours=24)

#: The stall grace above buys time for an attempt that might still be mid-flight — which
#: is what an open PR proves. A ticket with nothing queued AND no PR at all has produced
#: no evidence of an attempt at all, so waiting a day on it is waiting on nothing, and two
#: such claims close intake for a day at the shipped budget. A live attempt queues its next
#: task within minutes, so hours of neither is an attempt that is over, not one that is slow.
_DEFAULT_DEAD_GRACE = timedelta(hours=2)


@dataclass(frozen=True, slots=True)
class MarkerReconcileResult:
    """Outcome of one reconcile pass: the marker pks moved to each terminal state."""

    completed: tuple[int, ...] = ()
    abandoned: tuple[int, ...] = ()
    declined: tuple[int, ...] = ()

    @property
    def released(self) -> int:
        return len(self.completed) + len(self.abandoned) + len(self.declined)


class MarkerClaimFields(TypedDict, total=False):
    """The per-claim field overrides :meth:`ImplementedIssueMarkerManager.claim` writes.

    Every key is a concrete ``ImplementedIssueMarker`` column. ``claim`` forwards
    these as ``get_or_create`` defaults on a first observation and, on an ABANDONED
    re-claim, merges them over the reset payload; ``total=False`` because a caller
    supplies only the subset it wants to set.
    """

    state: "ImplementedIssueMarker.State"
    dispatched_at: datetime
    ticket: None
    head_sha: str
    claim_ref_sha: str
    claimed_by_instance: str
    claim_lineage: str


class ImplementedIssueMarkerManager(models.Manager["ImplementedIssueMarker"]):
    def claim(
        self, issue_url: str, overlay: str = "", **kw: Unpack[MarkerClaimFields]
    ) -> "ImplementedIssueMarker | None":
        """Claim *issue_url* for dispatch, returning the marker or ``None`` if unavailable.

         A first observation inserts a DISPATCHED row. A live (non-terminal), COMPLETED
         or DECLINED row returns ``None`` — the issue is in flight, already implemented,
         or one an operator cancelled. An ABANDONED row (a given-up consideration record) is RE-CLAIMED
        : before the fix ``get_or_create`` returned ``None`` for ANY existing row, so
         an abandoned issue could never be re-claimed — permanently skipped by intake. The
         re-claim is a conditional UPDATE (the affected-row count is the CAS token), so
         exactly one concurrent re-claimer wins and resets the row to a fresh
         DISPATCHED claim; the loser gets ``None``.
        """
        if not issue_url:
            return None
        from teatree.instance_id import instance_id

        kw.setdefault("claimed_by_instance", instance_id())
        row, created = self.get_or_create(issue_url=issue_url, overlay=overlay, defaults=dict(kw))
        if created:
            return row
        reclaimed = self._reclaim(row, **kw)
        return row if reclaimed else None

    def _reclaim(self, row: "ImplementedIssueMarker", **fields: Unpack[MarkerClaimFields]) -> bool:
        reset: MarkerClaimFields = {
            "state": ImplementedIssueMarker.State.DISPATCHED,
            "dispatched_at": timezone.now(),
            "ticket": None,
            "head_sha": "",
            "claim_ref_sha": "",
            "claim_lineage": "",
            **fields,
        }
        if not self.filter(pk=row.pk, state=ImplementedIssueMarker.State.ABANDONED).update(**reset):
            return False
        row.refresh_from_db()
        return True

    def cache_from_fleet_claim(
        self, issue_url: str, overlay: str, *, claim_ref_sha: str, claimed_by_instance: str, claim_lineage: str
    ) -> "ImplementedIssueMarker":
        """Record the marker as a CACHE of a won fleet claim ref (Stage 2).

        Called by the issue-implementer dispatch AFTER the cross-instance mutex
        (``teatree.core.fleet.claim``) granted the ref, so exactly-once was already
        enforced by the server. Unlike :meth:`claim` (which returns ``None`` on a
        pre-existing row), this always returns a usable marker stamped with the
        fencing sha and the claim lineage the ship gate re-verifies — the ref is the
        authority, the row its cache; a re-steal restamps both. The fleet wiring
        lives in the dispatch layer, not here, so the model layer keeps no dependency
        on the higher ``teatree.core`` coordination modules.
        """
        fields: MarkerClaimFields = {
            "claim_ref_sha": claim_ref_sha,
            "claimed_by_instance": claimed_by_instance,
            "claim_lineage": claim_lineage,
        }
        with transaction.atomic():
            row, _created = self.update_or_create(issue_url=issue_url, overlay=overlay, defaults=dict(fields))
            if row.state == ImplementedIssueMarker.State.ABANDONED:
                self._reclaim(row, **fields)
        return row

    def decline(
        self, issue_url: str, overlay: str, *, ticket: "Ticket | None" = None, only: Q | None = None
    ) -> "ImplementedIssueMarker | None":
        """Keep intake off *issue_url* with a DECLINED marker, the issue staying open; ``None`` if another marker stays.

        The one writer of an issue's declined marker: a retired author ticket, an admin's ignore and a start answered
        never go through it, while ``reconcile_stale`` alone releases a cancelled attempt by pk. A COMPLETED marker is
        never rewritten, and *only* narrows which other existing markers may be.
        """
        if not issue_url or (ticket is not None and ticket.role != ticket.Role.AUTHOR):
            return None
        declined = ImplementedIssueMarker.State.DECLINED
        marker, created = self.get_or_create(
            issue_url=issue_url, overlay=overlay, defaults={"state": declined, "ticket": ticket}
        )
        replaceable = Q(pk=marker.pk) & ~Q(state__in=(ImplementedIssueMarker.State.COMPLETED, declined)) & (only or Q())
        return marker if created or self.filter(replaceable).update(state=declined) else None

    def in_flight_count(self, overlay: str) -> int:
        return self.filter(overlay=overlay).exclude(state__in=ImplementedIssueMarker.State.terminal()).count()

    def find_stale(
        self,
        overlay: str = "",
        *,
        orphan_grace: timedelta | None = None,
        stall_grace: timedelta | None = None,
        dead_grace: timedelta | None = None,
    ) -> MarkerReconcileResult:
        """Classify — WITHOUT mutating — which non-terminal markers are reconcilable.

        Five ways a marker stops being legitimately in flight, and each frees its
        budget slot:

        TERMINAL — its ticket reached a ``Ticket.marker_release_states()`` state → COMPLETED.
        LANDED — its ticket's PR merged → COMPLETED, on that fact alone and with no grace.
        GONE — no ticket exists for its issue and either it is :meth:`_hollow` (proof
        enough on its own) or it outlived ``orphan_grace`` → ABANDONED.
        CANCELLED — an operator cancelled the attempt → DECLINED, with no grace.
        STALLED — its ticket exists but died past a grace (:meth:`_ticket_stalled`) → ABANDONED.

        CANCELLED outranks STALLED because the two are indistinguishable by age alone:
        a cancelled attempt has nothing queued and no PR, so the dead grace released it
        as ABANDONED — the one state :meth:`ImplementedIssueMarkerManager.claim` resets —
        and intake handed the same issue back two hours later. It needs no grace of its
        own: the grace buys time for an attempt that might still be alive, and a human
        already said this one is over.

        LANDED exists because PR_OPENED is deliberately NOT a release state (it means
        "PR open, not yet landed"), so a ticket frozen at PR_OPENED after its PR merged
        satisfies no release condition its own FSM will ever reach, and waits out the
        stall grace for a step it will never take.

        STALLED is the gap between TERMINAL and GONE: a dispatch that got as far as
        creating a ticket and then died leaves a non-terminal ticket forever, so
        neither of those branches can ever fire and the slot is held for good. Its
        grace is ``stall_grace`` only while an OPEN PR proves the attempt is genuinely
        mid-flight; with nothing queued and no PR at all the attempt is over rather
        than slow, and the much shorter ``dead_grace`` governs.

        Tickets are matched by ``issue_url``, the canonical unique key the release
        signal also keys on. ``overlay=""`` spans every overlay. The doctor
        jam-signature check reads this preview; the loop and CLI mutate via
        :meth:`reconcile_stale`.
        """
        from teatree.core.models.ticket import Ticket

        terminal_states = Ticket.marker_release_states()
        now = timezone.now()
        orphan_cutoff = now - (_DEFAULT_ORPHAN_GRACE if orphan_grace is None else orphan_grace)
        stall = _DEFAULT_STALL_GRACE if stall_grace is None else stall_grace
        stall_cutoff = now - stall
        # Capped by the stall grace, never longer than it: the dead branch exists to
        # release SOONER than a mid-flight attempt, so an operator shortening the stall
        # grace (`--stall-grace-hours 0`) must not find the PR-less claims held longer.
        dead_cutoff = now - min(stall, _DEFAULT_DEAD_GRACE if dead_grace is None else dead_grace)
        non_terminal = self.exclude(state__in=ImplementedIssueMarker.State.terminal())
        if overlay:
            non_terminal = non_terminal.filter(overlay=overlay)

        completed: list[int] = []
        abandoned: list[int] = []
        declined: list[int] = []
        for marker in non_terminal.iterator():
            if not marker.issue_url:
                continue
            ticket = Ticket.objects.filter(issue_url=marker.issue_url).only("pk", "state").first()
            if ticket is None:
                if self._hollow(marker) or marker.dispatched_at <= orphan_cutoff:
                    abandoned.append(marker.pk)
            elif ticket.state in terminal_states or self._pr_landed(ticket):
                completed.append(marker.pk)
            elif self._has_active_task(ticket):
                continue
            elif ticket.newest_task_was_cancelled():
                declined.append(marker.pk)
            elif self._ticket_stalled(
                ticket, marker, cutoff=stall_cutoff if self._has_open_pr(ticket) else dead_cutoff
            ):
                abandoned.append(marker.pk)
        return MarkerReconcileResult(completed=tuple(completed), abandoned=tuple(abandoned), declined=tuple(declined))

    @staticmethod
    def _hollow(marker: "ImplementedIssueMarker") -> bool:
        """True when this claim's ticket was created and has since been deleted.

        ``TICKET_CREATED`` is written only alongside the ticket FK, so a marker in that
        state whose issue has no ticket proves the dispatch got that far and its ticket
        is gone. The orphan grace covers a dispatch that has not created its ticket YET,
        which this class provably is not — waiting it out would hold intake budget for
        every crashed dispatch.
        """
        return marker.state == ImplementedIssueMarker.State.TICKET_CREATED

    @staticmethod
    def _pr_landed(ticket: "Ticket") -> bool:
        """True when a PR for *ticket* has merged — the work arrived, however the FSM reads."""
        from teatree.core.models.pull_request import PullRequest

        return PullRequest.objects.filter(ticket=ticket, state=PullRequest.State.MERGED).exists()

    @staticmethod
    def _has_open_pr(ticket: "Ticket") -> bool:
        """True when *ticket* has a PR that is neither landed nor abandoned."""
        from teatree.core.models.pull_request import PullRequest

        return PullRequest.objects.live().filter(ticket=ticket).exists()

    @staticmethod
    def _has_active_task(ticket: "Ticket") -> bool:
        """True while something PENDING or CLAIMED can still move *ticket*.

        Asked once for both the cancelled and the stalled branch: a live task means
        the attempt is not over however its last one ended, so a queued task holds
        the slot no matter how old the claim is — and a re-queue after a cancel is
        exactly the "something changed" that puts the issue back in play.
        """
        # apps.get_model, not a direct import: task.py imports ticket.py at module scope (real cycle).
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        return task_model.objects.filter(ticket=ticket, status__in=task_model.Status.active()).exists()

    @staticmethod
    def _last_progress_at(ticket: "Ticket") -> "datetime | None":
        """When *ticket* last did something that was not a failure.

        A FAILED task is the attempt NOT moving, so counting it as recency lets a crash
        loop renew its own lease: fail, re-queue, fail again inside the grace, and the
        release cutoff advances forever while nothing lands. Such a claim can hold
        a slot for hours across several failed coding tasks.

        Read with ``Max``, not ``order_by("-created_at")``: ``Task.created_at`` is
        nullable, and DESC ordering puts NULLs FIRST on PostgreSQL, so
        a single null-stamped row would make the ordering read back ``None`` and drop
        the recency half entirely. ``Max`` ignores NULLs.
        """
        # apps.get_model, not a direct import: task.py imports ticket.py at module scope (real cycle).
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        progressed = task_model.objects.filter(ticket=ticket).exclude(status=task_model.Status.FAILED)
        return progressed.aggregate(latest=models.Max("created_at"))["latest"]

    @staticmethod
    def _ticket_stalled(ticket: "Ticket", marker: "ImplementedIssueMarker", *, cutoff: datetime) -> bool:
        """True when *ticket*'s attempt is DEAD rather than merely slow.

        Dead means the newest thing that MOVED it — its last non-failed task, or the
        claim itself when it never got one — predates *cutoff*, with the caller having
        already established that no task is still being worked. That keeps a long-running
        attempt safe: recent progress holds the slot however slow the attempt is.
        """
        last_progress_at = ImplementedIssueMarkerManager._last_progress_at(ticket)
        return max(marker.dispatched_at, last_progress_at or marker.dispatched_at) <= cutoff

    def reconcile_stale(
        self,
        overlay: str = "",
        *,
        orphan_grace: timedelta | None = None,
        stall_grace: timedelta | None = None,
        dead_grace: timedelta | None = None,
    ) -> MarkerReconcileResult:
        """Release stale markers so the in-flight budget self-heals.

        Terminal-ticket and merged-PR markers → COMPLETED; gone-ticket orphans past
        the grace and stalled-ticket attempts past their grace → ABANDONED (mirroring
        the give-up semantics ABANDONED already carries, so the issue becomes claimable
        again through :meth:`claim`'s re-claim path); operator-cancelled attempts →
        DECLINED, terminal but outside that re-claim path. Idempotent: a second pass
        finds the just-released rows terminal and is a no-op. Returns the same
        :class:`MarkerReconcileResult` :meth:`find_stale` computes.
        """
        result = self.find_stale(overlay, orphan_grace=orphan_grace, stall_grace=stall_grace, dead_grace=dead_grace)
        if result.completed:
            self.filter(pk__in=result.completed).update(state=ImplementedIssueMarker.State.COMPLETED)
        if result.abandoned:
            self.filter(pk__in=result.abandoned).update(state=ImplementedIssueMarker.State.ABANDONED)
        if result.declined:
            self.filter(pk__in=result.declined).update(state=ImplementedIssueMarker.State.DECLINED)
        return result


class ImplementedIssueMarker(models.Model):
    class State(models.TextChoices):
        DISPATCHED = "dispatched", "Dispatched"
        TICKET_CREATED = "ticket_created", "Ticket created"
        #: The ticket shipped and merged/delivered (or was ignored) — released from the
        #: in-flight budget on ticket completion. Distinct from ABANDONED, which stays
        #: reserved for give-up / fleet-claim-steal semantics.
        COMPLETED = "completed", "Completed"
        ABANDONED = "abandoned", "Abandoned"
        #: An operator cancelled the attempt. Terminal like ABANDONED, so the
        #: budget still self-heals — but OUTSIDE the re-claim path, because ABANDONED
        #: is the one state ``claim`` resets, and a cancel that intake undoes two hours
        #: later is not a decision the operator gets to make.
        DECLINED = "declined", "Declined by an operator"

        @classmethod
        def terminal(cls) -> tuple[str, ...]:
            """States that no longer consume the max-concurrent budget."""
            return (cls.COMPLETED, cls.ABANDONED, cls.DECLINED)

        @classmethod
        def relinquished(cls) -> tuple[str, ...]:
            """Terminal states in which the attempt was LET GO rather than finished.

            The distinction COMPLETED does not share: nobody is doing this work, so a
            caller still asserting ownership of it (a refreshed fleet claim ref, a
            completion rewrite) is asserting something untrue.
            """
            return (cls.ABANDONED, cls.DECLINED)

    issue_url = models.URLField(max_length=512)
    overlay = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=16, choices=State.choices, default=State.DISPATCHED)
    ticket = models.ForeignKey(
        "core.Ticket",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="implemented_issue_markers",
    )
    dispatched_at = models.DateTimeField(default=timezone.now)
    head_sha = models.CharField(max_length=64, blank=True, default="")
    #: The fleet ``instance_id`` that claimed this issue, for cross-instance
    #: reconciliation; the fence compares the process's own id, not this column.
    claimed_by_instance = models.CharField(max_length=64, blank=True, default="")
    #: The Stage 2 fleet-claim CAS token: the sha of the commit
    #: ``refs/teatree/claims/<slug>`` points at when this instance won the mutex,
    #: re-stamped by every heartbeat. Empty when the claim was granted local-only.
    #: Non-empty marks the ticket as fenced; the fence passes on this sha, or on a tip
    #: whose record carries this instance's id and ``claim_lineage``.
    claim_ref_sha = models.CharField(max_length=64, blank=True, default="")
    #: The tenure token of the fleet claim this instance won (``ClaimMeta.lineage``).
    #: Empty for a claim won before lineages; such a marker keeps strict sha equality.
    claim_lineage = models.CharField(max_length=32, blank=True, default="", db_default="")

    objects: ClassVar[ImplementedIssueMarkerManager] = ImplementedIssueMarkerManager()

    class Meta:
        db_table = "teatree_implemented_issue_marker"
        ordering: ClassVar = ["-dispatched_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["issue_url", "overlay"],
                name="uniq_impl_issue_url_overlay",
            ),
        ]

    def __str__(self) -> str:
        return f"impl-issue<{self.pk}:{self.issue_url}@{self.state}>"

    @property
    def dispatch_token(self) -> str:
        return f"{self.pk}:{self.dispatched_at.isoformat()}:{self.claim_lineage}"
