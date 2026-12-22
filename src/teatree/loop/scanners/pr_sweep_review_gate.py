"""The review-arm the PR sweep fires when it refuses to self-merge.

Split out of :mod:`teatree.loop.scanners.pr_sweep` for the same reason as its
``pr_sweep_*`` siblings: the scanner module holds the decision ladder, and the
mechanics each rung reaches for live beside the rule they serve.

Arming is best-effort by design — every refusal degrades to "no task armed"
rather than aborting the sweep, because the flag-level signal has already
surfaced the PR. Four refusals are deliberate, not defensive. A missing
dispatcher or the flag being off means the overlay never opted in. A PR the
operator did not author is skipped: ``list_open_prs`` returns every open
PR in a watched repo, colleagues' included, and auto-scheduling a colleague's PR
wastes a dispatch and risks an unattended review note on their work. A PR whose
ticket holds a live EXTERNAL delivery lease is skipped — a
hand-dispatched reviewer is already on it, and the loop's own FSM never stamps
that lease, so a genuinely unowned own green PR still arms. A PR a reviewing task
is ALREADY open on is skipped for the same reason with a different owner: the
self-PR scanner's reviewer dedups through its own ledger, which this arm's
per-head claim cannot see, so one green head bought two reviews of one tree.

A head carrying an unreconciled HOLD is refused first and armed once: the ledger
re-arms a spent head for one review that must answer every held point, and no later review
is armed over the same hold, so a pass authorizes nothing until it answers the hold.
"""

import logging
from dataclasses import dataclass

from django.db import transaction

from teatree.core.factory.task_relevance import RUBRIC_AMENDMENT_MARKER
from teatree.core.gates.rubric_gate import plan_is_bypassed, read_changed_paths, ticket_pr_changed_paths
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.loop_run_registry import SHIP_LOOP_NAME
from teatree.core.models import Rubric, Task, Ticket
from teatree.core.models.auto_review_dispatch import build_review_contract
from teatree.core.models.rubric_test_only import apply_test_only_rule, rule_can_act
from teatree.core.review.rubric_grading import (
    GRADING_PHASE,
    grading_marker,
    grading_reason,
    needs_grading_at,
    regrade_failed_rows,
)
from teatree.loop.scanners.pr_sweep_decision import (
    head_review_state,
    own_or_same_repo,
    pr_ticket_under_external_delivery,
)
from teatree.loop.scanners.pr_sweep_ports import ReviewDispatcher
from teatree.loop.scanners.pr_sweep_types import (
    CLEAR_PRESENT_UNUSABLE_REASON,
    HeadReview,
    MergeAttempt,
    PrSummary,
    skip_attempt,
)
from teatree.utils.pr_ref import PrRef

__all__ = [
    "REVIEW_ROUNDS_EXHAUSTED",
    "ReviewArmContext",
    "arm_cold_review",
    "held_head_attempt",
    "no_review_attempt",
    "regrade_if_a_failed_row_changed",
    "review_in_flight_for_pr",
    "rubric_hold",
]

logger = logging.getLogger(__name__)
REVIEW_ROUNDS_EXHAUSTED = "review_rounds_exhausted"


@dataclass(frozen=True, slots=True)
class ReviewArmContext:
    """The sweep collaborators the review-arm needs, bundled per call.

    Mirrors :class:`~teatree.loop.scanners.pr_sweep_branch_update.RemedyContext`.
    *dispatcher* is ``None`` and *enabled* is ``False`` on an overlay that never
    opted into unattended review dispatch; *self_identities* scopes the arm to
    the operator's own PRs; *overlay* attributes the enqueued task.
    """

    dispatcher: ReviewDispatcher | None
    enabled: bool
    self_identities: tuple[str, ...] = ()
    overlay: str = ""


def review_in_flight_for_pr(*, pr_url: str) -> bool:
    """True iff a reviewing Task is already open on the ticket that IS this PR.

    Two arms reach the same head. The self-PR scanner mints its reviewer through
    :class:`~teatree.core.models.self_pr_review_claim.SelfPrReviewClaim`; this sweep
    arms one through :class:`~teatree.core.models.auto_review_dispatch.AutoReviewDispatch`.
    Each ledger dedups per head, but they dedup INDEPENDENTLY, so a green head
    reliably bought two cold reviews of one tree. The per-MR
    :class:`~teatree.core.models.mr_review_lock.MRReviewLock` the arm already takes
    says exactly this, but the other arm's task never takes it, so the question is
    asked here rather than by admitting a second writer to that lock.

    Deferring costs the sweep nothing: the in-flight reviewer records the very
    verdict the next sweep merges (or holds) on. Only a NON-terminal task counts, so
    a reviewer that died leaves the head armable on the next pass — this defers a
    review, it can never latch one out.
    """
    from teatree.core.models import Task

    if not pr_url:
        return False
    return Task.objects.pending_in_phase("reviewing").filter(ticket__issue_url=pr_url).exists()


def held_head_attempt(pr: PrSummary, *, review: HeadReview, armed: bool = False) -> MergeAttempt:
    """The refusal a held head produces; *armed* says whether its one answering review was armed.

    Lives beside :func:`arm_cold_review` because it is the same doctrine seen from
    the other side: a verdict added to a head somebody is holding authorises nothing
    until it answers every held point, so the ledger arms such a head once. The
    verdict refs ride out to the signal so the owner DM names who stands where —
    nothing merged here, so ``authorizing_verdict`` carries the PASS standing beside
    the hold, whichever of the two was recorded last.
    """
    return MergeAttempt(
        slug=pr.slug,
        pr_id=pr.number,
        decision="flag_held",
        reason=review.hold_reason,
        url=pr.url,
        review_dispatched=armed,
        held_verdicts=review.held_verdicts,
        authorizing_verdict=review.standing_merge_safe,
    )


def arm_cold_review(pr: PrSummary, *, ctx: ReviewArmContext) -> bool:
    """Enqueue the claimable review task for *pr*; return whether one was armed."""
    if not ctx.enabled or ctx.dispatcher is None:
        return False
    if not own_or_same_repo(pr, self_identities=ctx.self_identities):
        return False
    if pr_ticket_under_external_delivery(slug=pr.slug, pr_id=pr.number, pr_url=pr.url):
        return False
    if review_in_flight_for_pr(pr_url=pr.url):
        return False
    try:
        return ctx.dispatcher.enqueue(
            slug=pr.slug,
            pr_id=pr.number,
            head_sha=pr.head_sha,
            pr_url=pr.url,
            overlay=ctx.overlay,
        )
    except Exception:
        logger.exception("pr_sweep failed to enqueue auto-review task for %s#%d", pr.slug, pr.number)
        return False


def no_review_attempt(pr: PrSummary, *, unusable_clear: bool, exhausted: bool, ctx: ReviewArmContext) -> MergeAttempt:
    return MergeAttempt(
        slug=pr.slug,
        pr_id=pr.number,
        decision="flag_no_review",
        reason=REVIEW_ROUNDS_EXHAUSTED
        if exhausted
        else (CLEAR_PRESENT_UNUSABLE_REASON if unusable_clear else "solo_overlay_no_review"),
        url=pr.url,
        review_dispatched=False if exhausted else arm_cold_review(pr, ctx=ctx),
    )


def recover_rubric(pr: PrSummary, *, ctx: ReviewArmContext) -> str:
    eligible = (
        ctx.enabled
        and ctx.dispatcher is not None
        and own_or_same_repo(pr, self_identities=ctx.self_identities)
        and not pr_ticket_under_external_delivery(slug=pr.slug, pr_id=pr.number, pr_url=pr.url)
        and not review_in_flight_for_pr(pr_url=pr.url)
    )
    if (
        not eligible
        or head_review_state(slug=pr.slug, pr_id=pr.number, head_sha=pr.head_sha).authorizing_verdict is None
    ):
        return ""
    ticket = resolve_gated_ticket(slug=pr.slug, pr_id=pr.number)
    if ticket is None or ticket.role == Ticket.Role.REVIEWER or plan_is_bypassed(ticket):
        return ""
    if rule_can_act(ticket):
        ref = PrRef(slug=pr.slug, pr_id=pr.number, host_kind=pr.host_kind)
        merging = read_changed_paths(lambda: CodeHostQuery.for_ref(ref).pr_changed_paths())
        apply_test_only_rule(ticket, ticket_pr_changed_paths(ticket, merging))
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        rubric = Rubric.objects.active_for_ticket(ticket)
        if rubric is None or not rubric.criteria.exists():
            phase = "planning"
            marker = f"{RUBRIC_AMENDMENT_MARKER}{pr.slug.casefold()}#{pr.number}"
            reason = (
                f"{marker}\nRecord a planning amendment for {pr.url} on owning ticket {ticket.pk}. "
                f"Read the full current issue and comments and return a complete plan whose acceptance_criteria "
                f"declare every unmet acceptance item. Preserve existing plan scope and gates."
            )
        elif needs_grading_at(rubric, pr.head_sha):
            phase = GRADING_PHASE
            marker = grading_marker(rubric, slug=pr.slug, pr_id=pr.number, head_sha=pr.head_sha)
            contract = build_review_contract(slug=pr.slug, pr_id=pr.number, head_sha=pr.head_sha, pr_url=pr.url)
            reason = grading_reason(ticket, marker=marker, contract=contract)
        else:
            return ""
        if (
            ticket.tasks.filter(phase=phase, status__in=Task.Status.active()).exists()
            or ticket.tasks.filter(phase=phase, execution_reason__startswith=marker + "\n").exists()
        ):
            return phase
        from teatree.core.models.task_enqueue import enqueue_phase_task_or_skip

        enqueue_phase_task_or_skip(
            ticket=ticket, phase=phase, reason=reason, agent_id="rubric-recovery", loop_duty=SHIP_LOOP_NAME
        )
        return phase


def regrade_if_a_failed_row_changed(pr: PrSummary, *, ctx: ReviewArmContext) -> None:
    eligible = (
        ctx.enabled
        and ctx.dispatcher is not None
        and own_or_same_repo(pr, self_identities=ctx.self_identities)
        and not pr_ticket_under_external_delivery(slug=pr.slug, pr_id=pr.number, pr_url=pr.url)
        and not review_in_flight_for_pr(pr_url=pr.url)
    )
    ticket = resolve_gated_ticket(slug=pr.slug, pr_id=pr.number) if eligible else None
    if ticket is not None and not plan_is_bypassed(ticket):
        ref = PrRef(slug=pr.slug, pr_id=pr.number, host_kind=pr.host_kind)
        regrade_failed_rows(ticket, ref=ref, head_sha=pr.head_sha, pr_url=pr.url, loop_duty=SHIP_LOOP_NAME)


def rubric_hold(pr: PrSummary, *, ctx: ReviewArmContext) -> MergeAttempt | None:
    phase = recover_rubric(pr, ctx=ctx)
    return skip_attempt(pr, reason=f"rubric_{phase}_required") if phase else None
