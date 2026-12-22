"""Idempotency ledger + claimable-task factory for auto-review dispatch.

When ``PrSweepScanner`` finds an OWN, CI-green, mergeable, non-draft PR on a full-autonomy overlay
with no recorded independent cold-review, it cannot merge — the maker≠checker boundary forbids
self-attestation. ``enqueue`` records a row keyed on ``(slug, pr_id, head_sha)`` and creates the
claimable ``Task(phase=reviewing)`` the worker dispatches to ``t3:reviewer``. The reviewer
cold-reviews the PR and records a ``merge_safe`` :class:`ReviewVerdict` bound to the reviewed head;
recording the verdict triggers the sweep merge on demand (``teatree.loop.sweep_on_demand``) instead
of waiting a full tick cadence, and the periodic sweep consumes the same verdict through
``head_review_state`` as the backstop. Dedup is per ``(PR, head_sha)``: a new push (new head) re-arms
exactly one new task; an open task for the same head never duplicates; a recorded verdict for the
head suppresses enqueue upstream (the PR never reaches ``flag_no_review``).

The claim carries a ``deadline`` and a terminal ``state``, in the shape
:class:`~teatree.core.models.mr_review_lock.MRReviewLock` established: a
dispatched review that ends without recording a verdict expires, and the next
sweep re-arms that head instead of leaving it permanently unmergeable.
``attempts`` bounds the retry at :data:`MAX_DISPATCH_ATTEMPTS`, so a review that
can never succeed saturates and is surfaced by the doctor's reconciliation
ledger rather than re-armed forever. ``mark_resolved`` is the terminal, fired
when a :class:`~teatree.core.models.review_verdict.ReviewVerdict` lands for the
head.

``mark_refused`` is the OTHER terminal. A reviewer can return a verdict the recorder
refuses outright — a ``merge_safe`` judgement over required checks the SAME reviewer
reported RED (:class:`~teatree.core.models.checks_admission.ChecksContradictionError`).
Nothing lands, so the head keeps no verdict, so the post-``deadline`` re-acquire below
arms another reviewer. The retries are BOUNDED by :data:`MAX_DISPATCH_ATTEMPTS` like any
other failing dispatch, and they are not waste: a later review often records a verdict
at that SAME head. So the latch fires only AT the bound, where nothing is left to spend.
What it buys is not saved runs but a named cause — a claim that stops at ``refused``
says the last reviewer contradicted its own checks report, where one that stops
saturated says only that three attempts ran out, which is what a crashed reviewer looks
like too.

A REFUSED row is terminal exactly like a RESOLVED one and is never re-acquired — but it
is a DISTINCT state because no verdict covers this tree, and reading it as "reviewed"
would be wrong for every consumer that asks. The safety valve is that the claim is keyed
per HEAD: a push mints a new ``head_sha``, which has no row, so it arms a fresh review
normally. A refusal latches one tree, never a pull request.

The twin :class:`~teatree.core.models.self_pr_review_claim.SelfPrReviewClaim` carries
an identical terminal through the same
:func:`~teatree.core.modelkit.expiring_claim.retire_head_claim` write. Identical is
the point: a refusal is RUN-scoped, so it retires only the claim that armed the run
(:attr:`~teatree.core.models.review_target.ReviewTarget.armed_by`) and frees no lock
on either path. Only :func:`~teatree.core.models.review_verdict.resolve_head_claims`
reaches both tables, because a recorded verdict is a fact about the TREE.

Mirrors :class:`teatree.core.models.red_mr_fix_attempt.RedMrFixAttempt`
(idempotent claim keyed on ``(pr_url, head_sha)``).

Also acquires the per-MR :class:`~teatree.core.models.mr_review_lock.MRReviewLock`
before dispatching: a PR that gets a new push while its PRIOR review is still in flight
(dispatched, not yet resolved) arms no second, concurrent reviewer for the new head —
the lock is per-``(slug, pr_id)``, not per-head, so it also dedups ACROSS heads.
"""

from typing import TYPE_CHECKING, ClassVar, cast

from django.apps import apps
from django.db import models, transaction
from django.utils import timezone

from teatree.core.modelkit.expiring_claim import live_claim_q, retire_head_claim
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.review_contract import ENVELOPE_FINDINGS_RULE
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models.finding_standard import PLANNING_BASIS, rests_only_on
from teatree.core.models.mr_review_lock import MRReviewLock
from teatree.core.models.per_head_claim import DEFAULT_DISPATCH_TTL, MAX_DISPATCH_ATTEMPTS, PerHeadClaim
from teatree.core.models.reviewer_assignment import assigned_reviewer_identity_at
from teatree.core.models.ticket_start_record import refuse_unapproved_start, start_refusal
from teatree.git_sha import is_commit_prefix, is_full_git_sha
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from datetime import datetime

    from teatree.core.modelkit.forge_readability import LiveHeadRead
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

#: The holder identity the loop scanner takes the per-MR review lock under. A
#: verdict recorded for a head this dispatch armed releases that lock; a verdict
#: from any other path does not (see :meth:`MRReviewLock.resolve`).
LOOP_SCANNER_HOLDER = "loop-scanner:auto-review-dispatch"


def build_review_contract(*, slug: str, pr_id: int, head_sha: str, pr_url: str) -> str:
    """The reviewer's standing contract, stamped into the task's execution_reason.

    The dispatched ``t3:reviewer`` cold-reviews the diff per /t3:review doctrine
    and RETURNS its verdict in the ``review_verdict`` result envelope. The phase
    carries the shell (``phase_tools.VERDICT_REVIEW_PHASES``), so the contract
    spends it: the verify-or-fail checkout and the diff-shape audit are named here
    rather than left for the reviewer to improvise. The ``t3 <overlay> review record``
    ban survives on its own merit — maker≠checker requires a different actor to write
    the row, so the orchestrator records the ``ReviewVerdict`` server-side from the
    returned envelope, which is the artifact the next pr_sweep merges on and which
    releases the review lock.
    """
    identity = assigned_reviewer_identity_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    return (
        f"Cold-review the diff of {slug}#{pr_id} ({pr_url}) per /t3:review doctrine at head "
        f"{head_sha[:8]}. You have the shell: check the reviewed head out with "
        f"`t3 review checkout {pr_url} --sha {head_sha}` (verify-or-fail; never a raw "
        f"`git worktree add <branch>`), audit the diff shape with `t3 review run {pr_url}`, and run the "
        f"affected tests in that checkout with `cd <worktree> && t3 <overlay> run tests -- <paths>` "
        f"(it provisions the bare checkout and reports the argv+cwd it spawned; never hand-roll a "
        f"raw pytest) before voting merge_safe. Then RETURN your verdict in the "
        f'result envelope: `"review_verdict": '
        f'{{"verdict": "merge_safe", "reviewed_sha": "{head_sha}", "reviewer_identity": '
        f'"{identity}", '
        f'"gh_verify_result": "green", "findings": [{{"severity": "low", '
        f'"summary": "<what you observed>", "file": "<path>", "line": 0}}]}}`. {ENVELOPE_FINDINGS_RULE} '
        f"If the branch has advanced since this dispatch, review the head it points at NOW and "
        f"return THAT full 40-char SHA — the recorder binds the verdict to it. "
        f"Your `reviewer_identity` is ASSIGNED as `{identity}` — return it verbatim; "
        f"an omitted or respelt value is replaced by it, and only a maker/coding/loop role still records nothing. "
        f"Do NOT run `t3 <overlay> review record` — maker≠checker requires a different "
        f"actor to write the row: the orchestrator records the ReviewVerdict at head {head_sha[:8]} from "
        f"your envelope, and pr_sweep consumes it to auto-merge this own PR."
    )


class AutoReviewDispatch(PerHeadClaim):
    """One auto-review dispatch for a PR head SHA — the dedup key + task link.

    The unique key ``(slug, pr_id, head_sha)`` deduplicates re-ticks: a second
    sweep on the same head returns the existing row and enqueues no new task.
    A new push (new head SHA) records a fresh row and arms exactly one new
    reviewing task. The ``task`` FK links the dispatch to the claimable
    ``Task(phase=reviewing)`` so the row is a faithful record of what was
    enqueued.
    """

    class State(models.TextChoices):
        DISPATCHED = "dispatched", "Dispatched"
        UNVERIFIED = "unverified", "Unverified"
        RESOLVED = "resolved", "Resolved"
        REFUSED = "refused", "Refused"
        SUPERSEDED = "superseded", "Superseded by a newer head"

    slug = models.CharField(max_length=255)
    pr_url = models.URLField(max_length=512, blank=True, default="")
    #: The head the verdict actually landed at, when the branch advanced past ``head_sha``
    #: mid-review. Empty on every claim whose reviewer bound to the head it was armed for.
    recorded_head_sha = models.CharField(max_length=64, blank=True, default="")
    task = models.ForeignKey(
        "core.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="auto_review_dispatches",
    )
    state = models.CharField(max_length=32, choices=State.choices, default=State.DISPATCHED)

    class Meta(PerHeadClaim.Meta):
        db_table = "teatree_auto_review_dispatch"
        verbose_name_plural = "auto review dispatches"
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["slug", "pr_id", "head_sha"],
                name="uniq_auto_review_slug_pr_head",
            ),
        ]

    def __str__(self) -> str:
        return f"auto-review<{self.pk}:{self.slug}#{self.pr_id}@{self.head_sha[:8]}>"

    @classmethod
    def mark_recorded_at(cls, *, slug: str, pr_id: int, head_sha: str, recorded_head_sha: str) -> bool:
        """Terminal: the review this claim armed recorded its verdict at a NEWER head.

        Returns ``True`` iff a row transitioned. :func:`~teatree.core.models.review_verdict.resolve_head_claims`
        keys on the head the verdict LANDED at, so a claim pinned to the pre-push head is
        invisible to it and would stay in flight until its deadline while the review it armed
        has already concluded. Stamping the recorded head is also what keeps the writer's key
        and the landed-work guard's key one fact rather than two.
        """
        return bool(
            cls.objects.filter(slug=slug, pr_id=pr_id, head_sha=head_sha, state__in=cls._ACTIVE_STATES).update(
                state=cls.State.RESOLVED,
                resolved_at=timezone.now(),
                recorded_head_sha=recorded_head_sha,
            )
        )

    @classmethod
    def mark_superseded(cls, *, slug: str, pr_id: int, head_sha: str) -> bool:
        """Terminal: the PR advanced past this head while the review it armed was running.

        Returns ``True`` iff a row transitioned. Asserts no verdict — like :meth:`mark_refused`
        and unlike :meth:`mark_resolved` — but for the opposite reason: not that this tree is
        unreviewable, that the PR has left it behind.

        Unlike :meth:`mark_refused` it DOES release the per-MR
        :class:`~teatree.core.models.mr_review_lock.MRReviewLock`. A refusal leaves some other
        reviewer possibly still running against the MR, so the lock must stand; here the lock is
        held for a tree that is no longer the PR's, and holding it would block the re-arm at the
        new head that IS the recovery. Without the release the branch that moved would wait out
        the lock's whole TTL before any reviewer could look at it again.
        """
        superseded = retire_head_claim(
            cls.objects.filter(state__in=cls._ACTIVE_STATES),
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            to_state=cls.State.SUPERSEDED,
        )
        if superseded:
            MRReviewLock.resolve(slug=slug, pr_id=pr_id, holder=LOOP_SCANNER_HOLDER)
        return superseded

    @classmethod
    def enqueue(
        cls,
        *,
        slug: str,
        pr_id: int,
        head_sha: str,
        pr_url: str = "",
        overlay: str = "",
    ) -> "AutoReviewDispatch | None":
        """Record the dispatch + create one claimable reviewing Task — idempotently.

        Returns the row (carrying the enqueued task) when a review was armed;
        ``None`` when it was not. A claim is armed on the first dispatch for
        ``(slug, pr_id, head_sha)``, and re-armed when an existing claim has
        EXPIRED without producing a verdict and has retry budget left — the
        dispatched reviewer died, so the head is un-reviewed and must not stay
        un-armable. ``None`` covers the four refusals: a live claim
        (a review really is in flight), a RESOLVED claim (a verdict already
        covers this exact tree), a REFUSED one (a verdict for this exact tree is
        structurally unrecordable and a human has been paged — see
        :meth:`mark_refused`), and a saturated one
        (:data:`MAX_DISPATCH_ATTEMPTS` reviews died — see :meth:`saturated`).

        A RESOLVED claim is re-armed once for a standing HOLD while no review was armed since the head's first hold
        was recorded, so a head gets at most one answering review whatever that review records and whoever holds it
        next. A head
        whose every standing HOLD is on the plan alone is armed for nothing, claim or no claim: an amended plan
        and its handoff review answer it.

        ``None`` also when the per-MR
        :class:`~teatree.core.models.mr_review_lock.MRReviewLock` is held for
        ``(slug, pr_id)`` — a review for a DIFFERENT (older) head on the same MR
        is still in flight (the lock is keyed on the MR, not the head, so
        it also dedups a fresh push arriving while the prior review hasn't
        concluded). The claim, the lock and the Task share one transaction, so a
        refused lock unwinds the claim instead of leaving a half-claimed head
        that would dedup the next tick out of arming a review nobody dispatched.

        A *head_sha* that is not a full sha is resolved to the PR's live head before anything is recorded,
        and refused with :class:`ValueError` when the live head is another commit or unreadable.
        """
        if not slug or not head_sha:
            return None
        head_sha = cls._full_head(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url)
        if (
            cls._only_the_plan_is_held(slug=slug, pr_id=pr_id, head_sha=head_sha)
            or start_refusal(
                ticket := cls.reviewer_ticket(slug=slug, pr_id=pr_id, pr_url=pr_url, overlay=overlay),
                phase="reviewing",
            )
            is not None
        ):
            return None
        cls._reopen_for_unanswered_hold(slug=slug, pr_id=pr_id, head_sha=head_sha)
        now = timezone.now()
        with transaction.atomic():
            row, created = cls.objects.get_or_create(
                slug=slug,
                pr_id=pr_id,
                head_sha=head_sha,
                defaults={
                    "pr_url": pr_url,
                    "overlay": overlay,
                    "state": cls.State.DISPATCHED,
                    "deadline": now + DEFAULT_DISPATCH_TTL,
                    "attempts": 1,
                },
            )
            if not created and not cls._reclaim(row, now=now):
                return None
            row.refresh_from_db()
            rearmed_task = None if created else row.task
            if cls._another_review_holds(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url, now=now) or (
                # Replaced, it would need the ticket's review slot. The head is armed again once either task ends.
                rearmed_task is not None and cls._runs_beside_the_slots_owner(rearmed_task)
            ):
                # Unwind the claim rather than strand it: a half-claimed head would dedup the next tick out of
                # arming a review that was never dispatched.
                transaction.set_rollback(True)
                return None
            task = cls._create_reviewing_task(
                ticket=ticket,
                contract=build_review_contract(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url),
            )
            row.task = task
            # Fence the lock this dispatch acquired, including a re-arm or reused task.
            row.dispatched_at = timezone.now()
            row.save(update_fields=["task", "dispatched_at"])
            if task.owns_phase_slot:
                task.owns_phase_slot = False
                task.save(update_fields=["owns_phase_slot"])
            if rearmed_task is not None and rearmed_task.pk != task.pk:
                cls._settle_replaced_task(rearmed_task, replacement=task)
        return row

    @staticmethod
    def _full_head(*, slug: str, pr_id: int, head_sha: str, pr_url: str) -> str:
        if is_full_git_sha(head_sha):
            return head_sha
        ref = pr_ref_from_url(pr_url)
        live = cast(
            "LiveHeadRead",
            get_resolver("pr_live_head")(slug=slug, pr_id=pr_id, host_kind=ref.host_kind if ref else "gitlab"),
        )
        live_head = live.sha.strip().lower()
        if live.unreadable or not is_full_git_sha(live_head) or not is_commit_prefix(head_sha, live_head):
            msg = f"cannot arm a review of {slug}#{pr_id} at {head_sha!r}: its live head differs or is unreadable"
            raise ValueError(msg)
        return live_head

    @classmethod
    def _only_the_plan_is_held(cls, *, slug: str, pr_id: int, head_sha: str) -> bool:
        holds = apps.get_model("core", "ReviewVerdict").objects.unreconciled_holds_at(
            slug=slug, pr_id=pr_id, head_sha=head_sha
        )
        return bool(holds) and all(rests_only_on(hold.structured_findings, (PLANNING_BASIS,)) for hold in holds)

    @classmethod
    def _reopen_for_unanswered_hold(cls, *, slug: str, pr_id: int, head_sha: str) -> None:
        """Make a spent head re-armable for a standing HOLD while no review was armed since its first hold."""
        spent = cls.objects.filter(
            slug=slug, pr_id=pr_id, head_sha=head_sha, state=cls.State.RESOLVED, attempts__lt=MAX_DISPATCH_ATTEMPTS
        )
        claim = spent.first()
        if claim is None:
            return
        verdicts = apps.get_model("core", "ReviewVerdict").objects
        at_head = verdicts.verdicts_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
        standing = verdicts.unreconciled_holds_at(slug=slug, pr_id=pr_id, head_sha=head_sha, at_head=at_head)
        first_hold_at = min((verdict.recorded_at for verdict in at_head if verdict.stands_as_hold()), default=None)
        if standing and first_hold_at is not None and claim.dispatched_at < first_hold_at:
            spent.update(state=cls.State.UNVERIFIED, resolved_at=None)

    @staticmethod
    def _another_review_holds(*, slug: str, pr_id: int, head_sha: str, pr_url: str, now: "datetime") -> bool:
        """Whether another reviewer is at the merge request; asking takes its lock when nobody holds it."""
        if MRReviewLock.acquire(slug=slug, pr_id=pr_id, holder=LOOP_SCANNER_HOLDER, mr_url=pr_url) is None:
            return True
        claims = apps.get_model("core", "SelfPrReviewClaim").objects.filter(
            live_claim_q(active={"dispatched"}, now=now),
            slug__iexact=slug,
            pr_id=pr_id,
            head_sha__iexact=head_sha,
        )
        return claims.exists()

    @staticmethod
    def _runs_beside_the_slots_owner(task: "Task") -> bool:
        """Whether *task* is still worked on while a review task no dispatch may adopt holds the ticket's slot."""
        if task.status != task.Status.CLAIMED or task.parent_task_id is not None or task.owns_phase_slot:
            return False
        reviews = type(task).objects.in_flight_for_phase(task.ticket.overlay, "reviewing").filter(ticket=task.ticket_id)
        return reviews.filter(
            owns_phase_slot=True, parent_task__isnull=True, self_pr_review_claims__isnull=True
        ).exists()

    @staticmethod
    def _settle_replaced_task(task: "Task", *, replacement: "Task") -> None:
        task.refresh_from_db(from_queryset=type(task).objects.select_for_update())  # select-for-update: caller-atomic
        if task.status == task.Status.CLAIMED and task.parent_task_id is None and not task.owns_phase_slot:
            # The old worker keeps its lease. The replacement now has the dispatch's independent identity.
            task.owns_phase_slot = True
            task.save(update_fields=["owns_phase_slot"])
        if task.status != task.Status.PENDING:
            return
        window = task.not_before
        parked = window is not None and window > timezone.now()
        if parked and (replacement.not_before is None or replacement.not_before < window):
            type(replacement).objects.filter(pk=replacement.pk).update(not_before=window)
            replacement.not_before = window
        task.fail(reason=f"{SUPERSEDED_PREFIX}the re-armed review of this head replaces it", by_holder=False)

    @staticmethod
    def reviewer_ticket(*, slug: str, pr_id: int, pr_url: str, overlay: str) -> "Ticket":
        from teatree.core.models.ticket import Ticket

        ticket, _ = Ticket.objects.get_or_create(
            issue_url=pr_url or f"{slug}#{pr_id}",
            defaults={"overlay": overlay, "role": Ticket.Role.REVIEWER},
        )
        return ticket

    @staticmethod
    def _create_reviewing_task(*, ticket: "Ticket", contract: str) -> "Task":
        from teatree.core.models.session import Session
        from teatree.core.models.task import Task

        refuse_unapproved_start(ticket, phase="reviewing")
        existing = (
            Task.objects.in_flight_for_phase(ticket.overlay, "reviewing")
            .filter(ticket=ticket, auto_review_dispatches__isnull=True, self_pr_review_claims__isnull=False)
            .order_by("-owns_phase_slot", "pk")
            .first()
        )
        if existing is not None:
            return existing
        session = Session.objects.create(ticket=ticket, agent_id="auto-review-dispatch")
        return Task.objects.create(
            ticket=ticket,
            session=session,
            phase="reviewing",
            execution_reason=contract,
            owns_phase_slot=False,
        )
