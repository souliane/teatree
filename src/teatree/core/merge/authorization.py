"""§17.4.3 identity/substrate authorization guards + the anti-vacuity wrapper.

The result type :class:`MergePrecheck` and the guard functions
:func:`_assert_clear_authorized` / :func:`_assert_anti_vacuity` that
:mod:`execution` runs before it binds the irreversible merge.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core import owner_grant_subjects
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.substrate_standing import resolve_overlay_by_repo_identity, substrate_standing_authorization
from teatree.core.models.mr_review_lock import MRReviewLock
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_verdict import HeadVerdictState, ReviewVerdict
from teatree.core.models.reviewer_identity import reviewer_independence_refusal
from teatree.core.review.head_provenance import MergeHead
from teatree.hooks.gate_escape import HELD_FILE_GATE
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.models import MergeClear

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MergePrecheck:
    """Outcome of :func:`assert_merge_preconditions`.

    ``verified_sha`` is the SHA the merge binds to (``expected_head_oid``).
    ``already_merged_sha`` is non-empty only when the §928 reconciliation
    fired: the forge reports the PR already MERGED at the exact reviewed tree
    (a lost post-hook), so the irreversible merge must be SKIPPED and the
    post hook run idempotently against the existing merge commit.
    ``expedited_by`` is non-empty only when the merge proceeded on PENDING
    live checks via the human-authorized expedite waiver (§17.4.3) —
    the authoriser stamped onto the ``MergeAudit`` row.

    ``standing_delegation_by`` is non-empty only when a substrate merge was
    authorized by the owner's standing substrate-merge grant rather than a per-PR
    recorded human approval — the owner id stamped onto the ``MergeAudit`` row so a
    standing-delegation merge stays distinguishable from an interactive one.
    """

    verified_sha: str
    already_merged_sha: str = ""
    expedited_by: str = ""
    standing_delegation_by: str = ""

    @property
    def needs_reconcile(self) -> bool:
        return bool(self.already_merged_sha)


@dataclass(frozen=True, slots=True)
class PresentedApprovals:
    """The two orthogonal approval ids re-presented at ``ticket merge`` (§17.4.3).

    ``human`` unlocks a substrate CLEAR (``--human-authorized``); ``expedite``
    waives a PENDING (never FAILED) required check on an expedite CLEAR
    (``--expedite-authorized``). Kept distinct so the substrate hold and the
    pending waiver can never cross-unlock (one presented token unlocks exactly
    one relaxation).
    """

    human: str = ""
    expedite: str = ""


def _assert_clear_actionable(clear: object, *, slug: str, pr_id: int) -> "MergeClear":
    """Step 1: a real, fully-populated, unconsumed :class:`MergeClear` row exists.

    Narrows the duck-typed *clear* to a :class:`MergeClear` — the ONE runtime
    boundary check the deeper guards then rely on (they take the narrowed type).
    Raises :class:`MergePreconditionError` when no actionable CLEAR backs the PR.
    """
    from teatree.core.models import MergeClear

    if not isinstance(clear, MergeClear):
        msg = f"no MergeClear row for {slug}#{pr_id} — refusing to merge (§17.4.3 step 1)"
        raise MergePreconditionError(msg)
    if not clear.is_actionable():
        msg = (
            f"MergeClear for {slug}#{pr_id} is not actionable (missing fields or already "
            f"consumed) — treated as absent (§17.4.2/§17.4.3 step 1)"
        )
        raise MergePreconditionError(msg)
    return clear


def _assert_verdict_not_smuggled(clear: "MergeClear", *, slug: str, pr_id: int, expedite: str) -> None:
    """The recorded reviewer verdict must be merge-safe (the raw-ORM-smuggle double-guard).

    ``MergeClear.issue()`` rejects a FAILED verdict at issue time and a PENDING
    one without a bound expedite waiver, but a row written directly via
    ``.objects.create()`` (fixture / migration / non-factory ORM path) could
    smuggle either past it. Re-check here so the live-CI re-check downstream can
    never stamp green over the reviewer's recorded HOLD when CI self-flips green —
    the green-over-HOLD class (§17.8 clause 3: the checker's recorded verdict is
    authoritative). FAILED is refused unconditionally; PENDING is accepted ONLY
    when the row carries a valid bound expedite waiver re-presented at merge time
    (mirroring ``expedite_pending_waived_by`` at the live-check step).
    """
    if clear.gh_verify_result == clear.VerifyResult.FAILED:
        msg = (
            f"MergeClear for {slug}#{pr_id} records gh_verify_result=failed — a FAILED required "
            f"check is a real red verdict; expedite can never waive it, so it can never authorize "
            f"a merge regardless of the live CI rollup (§17.4.2 / §17.8 clause 3)"
        )
        raise MergePreconditionError(msg)
    if clear.gh_verify_result != clear.VerifyResult.GREEN and not clear.expedite_pending_waived_by(expedite):
        msg = (
            f"MergeClear for {slug}#{pr_id} records gh_verify_result "
            f"({clear.gh_verify_result!r}), not green — the reviewer recorded a HOLD at the reviewed "
            f"tree. A PENDING (queued) verdict authorizes a merge ONLY via a re-presented, "
            f"tree-bound expedite waiver (`t3 <overlay> ticket merge <id> --expedite-authorized "
            f"<recorded-id>` on an expedite CLEAR); no valid waiver was presented (§17.4.2 / §17.8 "
            f"clause 3)"
        )
        raise MergePreconditionError(msg)


def _assert_reviewer_independent(clear: "MergeClear", *, executing_loop_identity: str) -> None:
    """The CLEAR's reviewer must be an independent cold reviewer, never the loop executing the merge (§17.8 clause 3).

    The rule is :func:`~teatree.core.models.reviewer_identity.reviewer_independence_refusal`; the merge gate and the
    MCP clear tool apply that one predicate.
    """
    if refusal := reviewer_independence_refusal(clear.reviewer_identity, executor=executing_loop_identity):
        raise MergePreconditionError(refusal)


def _record_held_file_grant(clear: "MergeClear") -> bool:
    """Whether a recorded owner grant lifts the held-file-name hold; the grant is named on the CLEAR for the audit."""
    if not clear.held_by_file_name_only():
        return False
    ticket_subjects = owner_grant_subjects.ticket_subjects(clear.ticket) if clear.ticket else []
    grant = OwnerGrant.objects.covering(HELD_FILE_GATE, ticket_subjects)
    if grant is None:
        return False
    clear.owner_grant = grant
    clear.save(update_fields=["owner_grant"])
    return True


def _assert_substrate_authorized(clear: "MergeClear", *, slug: str, pr_id: int, human: str) -> None:
    """Step 5: substrate is held for the owner unless a per-PR human sign-off unlocks it.

    Two guards. First: the human-substrate escape is substrate-only — presenting
    ``--human-authorized`` against a non-substrate CLEAR is refused outright so it
    can never short-circuit independent loop review of a logic/docs PR (invariant 8
    / §17.4.1). Second: a substrate-class PR is draft-locked and requires a recorded
    PER-PR human sign-off (invariant 4 / §17.4.3 step 5). By default substrate is
    NOT covered by the overlay's standing grant — not even at ``autonomy = full``:
    the owner's directive is that substrate (merge keystone, architecture spec,
    governance doc) PINGS-and-HOLDS. One opt-in lifts the hold without weakening
    any gate: the owner's recorded standing grant naming ``SUBSTRATE_AUTO_MERGE_GATE``
    for the owning overlay (via ``_standing_substrate_delegation``) — its owner id is
    what the headless ``pr_sweep`` presents as ``--human-authorized``, and this guard
    accepts it ONLY while the presented id still equals the one the grant records
    (revocable by deleting the grant). When neither the per-CLEAR ``human_authorizer``
    nor the standing grant is satisfied the held clear raises below, which the loop
    edge routes to the substrate-hold Slack ping; the AGENT still executes the
    authorized merge through this same SHA-bound, audited transition. The
    quality/safety floor is untouched; non-substrate changes self-merge unchanged.
    """
    presented = human.strip()
    if presented and not clear.is_substrate():
        msg = (
            f"--human-authorized presented for non-substrate MergeClear "
            f"({slug}#{pr_id}, blast_class={clear.blast_class}); the recorded-human-"
            f"approval path is substrate-only — a logic/docs CLEAR merges through "
            f"the loop, not via a human-approval escape hatch (invariant 8 / §17.4.1)"
        )
        raise MergePreconditionError(msg)

    if (
        clear.is_substrate()
        and not clear.human_merge_authorized_by(presented)
        and not _standing_substrate_delegation(clear, presented, resolved_slug=slug)
    ):
        if _record_held_file_grant(clear):
            return
        detail = (
            "no human authoriser recorded on the CLEAR — substrate is held for the owner, never auto-merged"
            if not clear.human_authorizer
            else f"the recorded authoriser {clear.human_authorizer!r} names no active admin"
            if not clear.human_authorizer_may_merge()
            else f"presented authoriser != recorded ({clear.human_authorizer!r})"
            if presented
            else "no --human-authorized presented at merge time"
        )
        msg = (
            f"MergeClear for {slug}#{pr_id} is blast_class=substrate — substrate "
            f"changes are held for the owner and are draft-locked (invariant 4); the "
            f"loop never auto-merges them, not even at autonomy=full (§17.4.3 step 5). "
            f"{detail.capitalize()}. The sanctioned path: issue `t3 <overlay> ticket "
            f"clear … --blast-class substrate --human-authorize <id>` (a per-PR "
            f"recorded approval), then the agent executes `t3 <overlay> ticket "
            f"merge <clear_id> --human-authorized <id>`"
        )
        raise MergePreconditionError(msg)


def _assert_clear_authorized(
    *,
    clear: object,
    executing_loop_identity: str,
    slug: str,
    pr_id: int,
    approvals: PresentedApprovals | None = None,
) -> "MergeClear":
    """The §17.4.3 identity/substrate authorization guards (steps 1 + 5), in order.

    Split out of :func:`assert_merge_preconditions` so the orchestration there
    reads as the ordered §17.4.3 sequence (authorize → SHA → reconcile → draft →
    checks). This function is itself the ordered composition of the four guard
    facets — actionable → verdict-not-smuggled → reviewer-independent →
    substrate-authorized — each raising :class:`MergePreconditionError` on the
    first failure, so the refusal ORDER is the visible sequence below. Returns the
    narrowed :class:`MergeClear` on success. ``approvals`` defaults to none
    presented (a loop-driven merge presents neither key).
    """
    approvals = approvals or PresentedApprovals()
    narrowed = _assert_clear_actionable(clear, slug=slug, pr_id=pr_id)
    _assert_verdict_not_smuggled(narrowed, slug=slug, pr_id=pr_id, expedite=approvals.expedite)
    _assert_reviewer_independent(narrowed, executing_loop_identity=executing_loop_identity)
    _assert_substrate_authorized(narrowed, slug=slug, pr_id=pr_id, human=approvals.human)
    return narrowed


def _resolve_clear_overlay_name(clear: "MergeClear", *, resolved_slug: str = "") -> str:
    """The overlay name to resolve autonomy against for *clear* — by REPO IDENTITY.

    The merge-approval gate is a property of the **repo**, not of whatever overlay token
    a ticket happens to carry. A repo's OWNING overlay (:func:`infer_overlay_for_url`
    over every overlay's ``get_workspace_repos``) is authoritative — a repo resolves to
    its OWNING overlay even when the linked ticket was mis-stamped with a different
    overlay at creation. Resolving the stored ``ticket.overlay`` first would invert
    this: a ticket created while the agent was typed as a *different* overlay (the
    ``T3_OVERLAY_NAME`` the CLI bridge stamps, or a loop scanner setting
    ``ticket.overlay = self.overlay_name``) carries the WRONG overlay. Two overlays can
    carry similar names while owning disjoint repo sets — the repo's owning overlay, not
    the typed token, decides the gate.

    Resolution order, first non-empty wins:

    1.  :func:`infer_overlay_for_url` on the CLEAR's stored ``slug`` — the repo's
        OWNING overlay, authoritative. Resolves only when the stored slug is an
        ``owner/repo`` (the merge-authorization path stores ``owner/repo``).
    2.  :func:`infer_overlay_for_url` on *resolved_slug* — the real
        ``owner/repo`` the merge keystone recovered for this CLEAR
        (:func:`resolve_pr_repo_slug` →
        :func:`_reconcile_slug_against_reviewed_sha`). The loop routinely
        issues a ticket-less substrate CLEAR whose stored ``slug`` is a *branch
        name* (``merge-candidate-working-repos``), not ``owner/repo`` — step 1
        returns ``""`` for it, so this step resolves the SAME repo the bound
        merge targets.
    3.  ``clear.ticket.overlay`` — the stored token, the LAST resort. Used only
        when repo identity is inconclusive (no overlay claims either slug, e.g.
        a repo not yet declared in any overlay's ``workspace_repos``), so an
        existing attribution is never discarded for a blank inference.

    Returns ``""`` when no source resolves an overlay (the fail-closed default).
    """
    return resolve_overlay_by_repo_identity(
        str(getattr(clear, "slug", "") or ""),
        resolved_slug,
        fallback=str(getattr(getattr(clear, "ticket", None), "overlay", "") or ""),
    )


def _standing_substrate_delegation(clear: "MergeClear", presented: str, *, resolved_slug: str = "") -> str:
    """Resolve the standing authorizer from the CLEAR's owning overlay at merge time.

    No presented id is needed. An explicit id must still match the owner the standing
    grant records. No grant means no delegation; deleting it revokes the delegation on
    the next attempt. Every quality gate remains in force.
    """
    if not clear.is_substrate():
        return ""
    overlay_name = _resolve_clear_overlay_name(clear, resolved_slug=resolved_slug)
    if not overlay_name:
        return ""
    return substrate_standing_authorization(overlay_name=overlay_name, presented_authorizer=presented).delegated_by


def _assert_anti_vacuity(clear: "MergeClear", head_sha: str) -> None:
    """Refuse a merge whose CLEAR ticket lacks a SHA-bound anti-vacuity proof.

    NO-OP when the CLEAR carries no ticket (the attestation lives on the ticket's durable
    ``extra``). The same gate runs by PR identity in
    :func:`assert_ticket_scoped_gates` at the shared merge chokepoint when an
    owning ticket resolves. A PR with no owning ticket remains outside this
    ticket-scoped gate; this keystone check itself stays single-ticket and reads only ``clear.ticket``.
    The :class:`AntiVacuityAttestationError` raised on a block is
    re-wrapped as a :class:`MergePreconditionError` so the merge command's
    single re-escalation path surfaces it (the loop never self-issues a
    replacement CLEAR).
    """
    from teatree.core.gates.anti_vacuity_gate import AntiVacuityAttestationError, check_anti_vacuity_attestation

    ticket = clear.ticket
    if ticket is None:
        return
    try:
        check_anti_vacuity_attestation(ticket, head_sha, transition="merge")
    except AntiVacuityAttestationError as exc:
        raise MergePreconditionError(str(exc)) from exc


def _assert_rubric_satisfied(
    clear: "MergeClear",
    head_sha: str,
    *,
    slug: str = "",
    pr_id: int = 0,
    read_diff: "Callable[[], list[str]] | None" = None,
) -> None:
    """Refuse a merge whose CLEAR ticket's rubric is not fully PASS at ``head_sha``.

    NO-OP only when the CLEAR carries no ticket (the rubric is FK'd to the ticket) —
    a ticketless CLEAR is
    graded instead by PR identity in :func:`assert_ticket_scoped_gates` at the shared
    merge chokepoint, which skips (and logs) a PR whose ticket resolves nowhere. The
    :class:`RubricNotSatisfiedError` raised on a block is re-wrapped as a
    :class:`MergePreconditionError` so the merge command's single re-escalation
    path surfaces it (the loop never self-issues a replacement CLEAR). Sibling of
    :func:`_assert_anti_vacuity`; called immediately after it, bound to the same
    just-verified live head SHA so a force-push invalidates the CLEAR, the
    attestation, and the rubric grade together.
    """
    from teatree.core.gates.rubric_gate import RubricNotSatisfiedError, check_rubric_satisfied

    ticket = clear.ticket
    if ticket is None:
        return
    try:
        check_rubric_satisfied(ticket, head_sha, transition="merge", read_diff=read_diff)
    except RubricNotSatisfiedError as exc:
        from teatree.core.review.rubric_grading import queue_grading_review_after_refusal

        queue_grading_review_after_refusal(
            ticket, slug=slug or clear.slug, pr_id=pr_id or clear.pr_id, head_sha=head_sha
        )
        raise MergePreconditionError(str(exc)) from exc


def assert_review_verdict_gate(
    *,
    slug: str,
    pr_id: int,
    head_sha: str,
) -> None:
    """Refuse the merge unless the effective verdict at the live head is merge_safe.

    The single chokepoint :func:`teatree.core.merge.execution.execute_bound_merge`
    runs this at its top, so NEITHER autonomous merge path — the keystone CLEAR
    path nor the solo-overlay bypass — can reach the forge squash PUT without a
    recorded INDEPENDENT cold-review (a non-self-attested
    :class:`~teatree.core.models.review_verdict.ReviewVerdict`, since
    ``ReviewVerdict.record`` forbids a maker/coding-agent/loop reviewer) that
    vouches for the EXACT live head. ``ReviewVerdict.reviewed_sha`` +
    ``is_stale_at`` give the head-SHA bind for free: a force-push moves the head,
    every prior verdict (PASS and HOLD) goes stale, and the gate fails closed.

    A standing HOLD blocks any pass at the same head. A new reviewed head, or an
    independent same-head ``ReviewHoldDisposition`` answering every point, lifts it; a CLEAR cannot.
    """
    head = head_sha.strip().lower()
    state = ReviewVerdict.objects.effective_state_at(slug=slug, pr_id=pr_id, head_sha=head)
    if state is HeadVerdictState.NO_MERGE_SAFE:
        msg = (
            f"no recorded merge_safe ReviewVerdict at the live head {head} for {slug}#{pr_id} — "
            f"refusing to merge. A merge requires an INDEPENDENT cold-review recorded "
            f"against the exact reviewed tree (`t3 <overlay> ticket clear …` records it as a "
            f"by-product, or `t3 <overlay> review record … --verdict merge_safe`). A force-push "
            f"moves the head and staleness invalidates every prior verdict, so re-record at the "
            f"new head."
        )
        raise MergePreconditionError(msg)
    if state is HeadVerdictState.HOLD:
        remedy = ReviewVerdict.objects.standing_hold_remedy_at(slug=slug, pr_id=pr_id, head_sha=head)
        msg = (
            f"an independent reviewer recorded a HOLD at this head ({head}) for {slug}#{pr_id} — "
            f"refusing to merge: {remedy}"
        )
        raise MergePreconditionError(msg)


def assert_no_active_review_lock(*, slug: str, pr_id: int) -> None:
    """Refuse the merge while a :class:`MRReviewLock` is actively held for the PR.

    Sibling of :func:`assert_review_verdict_gate` at the same chokepoint
    (:func:`teatree.core.merge.execution.execute_bound_merge`): a recorded
    ``merge_safe`` verdict at the live head is not enough on its own when a
    review is concurrently in flight (``review_dispatched``, not yet stale)
    for the SAME MR — that in-flight
    review could still be about to record a HOLD, and a merge racing ahead of
    it would land before the hold ever lands. No row, an ``idle``/``resolved``
    row, or an ``idle``/``resolved`` row mean "no review in flight" and the merge
    proceeds. An EXPIRED-but-unresolved lock (dispatched, deadline passed, no verdict
    ever recorded — a slow or crashed reviewer) is NOT silently treated as
    no-review: it is ESCALATED (a one-cycle refuse + a warning) and reconciled so a
    subsequent attempt proceeds, giving a slow reviewer's about-to-land HOLD a chance
    to be recorded (and caught by the verdict gate) rather than landing post-merge.
    """
    lock = MRReviewLock.active_lock_for(slug=slug, pr_id=pr_id)
    if lock is not None:
        msg = (
            f"a review is in flight for {slug}#{pr_id} — MRReviewLock state={lock.state!r} "
            f"holder={lock.holder!r} — refusing to merge until the lock resolves. "
            f"The lock clears when the in-flight review records its verdict, or expires on "
            f"its own once its dispatch deadline passes."
        )
        raise MergePreconditionError(msg)

    expired = MRReviewLock.expired_unresolved_lock_for(slug=slug, pr_id=pr_id)
    if expired is not None:
        logger.warning(
            "merge gate: expired-but-unresolved review lock for %s#%s (state=%r holder=%r) — "
            "escalating: refusing this attempt and reconciling so a slow reviewer's HOLD is not lost",
            slug,
            pr_id,
            expired.state,
            expired.holder,
        )
        # Reconcile now so the refuse is bounded to one cycle (never a permanent
        # lockout on the safety-critical merge path): the next attempt sees an
        # ``idle`` row and proceeds if no HOLD was recorded in the meantime.
        MRReviewLock.reconcile_stale()
        msg = (
            f"a dispatched review for {slug}#{pr_id} expired without recording a verdict "
            f"(state={expired.state!r} holder={expired.holder!r}) — refusing this merge attempt and "
            f"escalating. If the reviewer is slow, its HOLD can still land before the next "
            f"attempt; if it crashed, the lock has been reconciled and the next attempt proceeds."
        )
        raise MergePreconditionError(msg)


def assert_merge_provenance_trusted(*, slug: str, pr_id: int, host_kind: str = "gitlab") -> None:
    """Refuse the merge when the head branch is not proven to live in the target project (BLUEPRINT §17.4.3).

    Every sanctioned merge funnels through ``merge_ticket_pr`` and ``execute_bound_merge``, so a scanner that
    forgets provenance still cannot merge a fork's head. Who wrote the merge request is not part of the rule.
    """
    query = CodeHostQuery.for_ref(PrRef(slug=slug, pr_id=pr_id, host_kind=host_kind))
    stored_url = PullRequest.objects.recorded_pr_url(slug=slug, pr_id=pr_id, host_kind=host_kind)
    head = MergeHead(slug=slug, pr_url=stored_url or query.pr_web_url(), same_repo=query.pr_same_repo())
    if not head.needs_person():
        return
    msg = f"{slug}#{pr_id} cannot be merged by the factory: {head.refusal()}"
    raise MergePreconditionError(msg)
