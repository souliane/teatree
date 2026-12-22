"""Decision predicates + model queries for :mod:`teatree.loop.scanners.pr_sweep`.

The scanner core (:class:`PrSweepScanner`, the signal builders) lives in
``pr_sweep``; this module holds the pure check-classification predicates and the
``ReviewVerdict`` / external-delivery lookups the decision ladder consults (the
CLEAR lookup is its own concern, in ``pr_sweep_clear_lookup``). Splitting them out
keeps the scanner module focused on orchestration and under the module-health LOC
cap (same split rationale as ``pr_sweep_adapters``).
"""

import logging
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from teatree.core.review.head_provenance import MergeHead
from teatree.core.self_forge_identities import ForgeLogins, MergeRequestAuthor
from teatree.loop.pr_ticket_index import resolve_author_ticket
from teatree.loop.scanners.pr_sweep_types import HeadReview, MergeAttempt, PrSummary

if TYPE_CHECKING:
    from teatree.core.models.review_verdict import ReviewVerdict

logger = logging.getLogger(__name__)


def merge_head(pr: PrSummary) -> MergeHead:
    """The sweep's view of *pr*'s head provenance, decided by the same rule as the merge keystone."""
    return MergeHead(slug=pr.slug, pr_url=pr.url, same_repo=pr.same_repo)


def pr_authored_by_self(pr: PrSummary, *, self_identities: Iterable[str]) -> bool:
    return MergeRequestAuthor.who_wrote(pr.url, pr.author, login=ForgeLogins(pr.login, tuple(self_identities))).ours


def own_or_same_repo(pr: PrSummary, *, self_identities: tuple[str, ...]) -> bool:
    """True iff *pr* is the operator's own PR OR on a same-repo head branch.

    A same-repo bot PR is not authored by an operator
    identity yet IS trusted provenance, so the solo cold-review arm covers it too —
    otherwise it never gains the ``merge_safe`` verdict the sweep merges on. A fork
    (``same_repo is False`` / ``None``) is excluded, matching the strict fork-holds rung.
    """
    return pr_authored_by_self(pr, self_identities=self_identities) or pr.same_repo is True


def with_ci_context(attempt: MergeAttempt, *, pr: PrSummary, failing: set[str]) -> MergeAttempt:
    """Stamp the CI facts a CROSS-PR comparison needs onto *attempt*.

    The failing REQUIRED set and whether the run judged the CURRENT base are both
    already computed for the merge decision; carrying them out to the signal is
    what lets the set-level report compare PRs without re-listing them and
    running a second, divergent classifier over the same rollups. The PR
    URL rides along so the report can render a clickable ref for a plain skip.
    """
    return replace(
        attempt,
        failing_required=tuple(sorted(failing)),
        base_current=not pr.behind_main,
        url=attempt.url or pr.url,
    )


def red_required_at_stale_base(failing_required: set[str], *, behind_main: bool, conflicted: bool) -> bool:
    """True iff ≥1 REQUIRED check is failing against a base that has MOVED.

    *failing_required* is the set of required checks the CI gate reports as
    currently failing; *behind_main*
    comes from the ``Ref.compare`` behind-by read, so it is true for a
    behind branch whatever else is also wrong with it.

    *conflicted* is why that widening is safe: a conflicted branch is behind too,
    and it needs a human resolution, not a merge-update — so it is refused here
    rather than relying on the upstream conflict flag to keep it away.

    What makes a red verdict unreliable is not WHICH check failed but that the run
    judged a base the branch has since fallen behind — so this generalises the
    repo-state-only rule it replaces, which is now one instance of it. A
    repo-state check diffs the head against the base directly; a test check re-runs
    against the run's pinned OLD base. Either way a fix that landed on ``main``
    leaves the check red and a rerun cannot clear it, so the PR carries an
    UNKNOWN verdict and only a merge-update resolves it. An UP-TO-DATE branch's red
    IS its own verdict: it stays a bare ``ci_red`` skip, which is what stops a
    genuinely broken PR from being update-looped.
    """
    return bool(failing_required) and behind_main and not conflicted


def has_independent_cold_review(*, slug: str, pr_id: int, head_sha: str) -> bool:
    """True iff an unheld merge-safe verdict vouches for this exact head.

    A :class:`teatree.core.models.review_verdict.ReviewVerdict` is the
    durable record of a cold review; ``ReviewVerdict.record`` refuses a
    self-attested verdict (``is_independent_reviewer_identity``), so any row that
    exists was issued by an identity that is not the maker/coding-agent/
    loop. The bypass requires a ``merge_safe`` verdict bound to the live
    head SHA — a stale verdict reviewed a tree the PR no longer points at
    and cannot authorise the merge. A maker who is the only identity on
    the repo therefore cannot self-merge: no independent reviewer means no
    matching row and the auto-merge is refused.

    Returns ``False`` when a standing HOLD exists at the head, through
    ``ReviewVerdict.objects.effective_state_at`` — the rule
    :func:`assert_review_verdict_gate` reads, so the two cannot drift.
    """
    from teatree.core.models.review_verdict import HeadVerdictState, ReviewVerdict

    state = ReviewVerdict.objects.effective_state_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    return state is HeadVerdictState.MERGE_SAFE


def head_review_state(*, slug: str, pr_id: int, head_sha: str) -> HeadReview:
    """What the recorded verdicts say about *head_sha* — the holds, and the authorisation.

    The extra precondition on the autonomous, no-CLEAR solo-overlay merge, plus the
    record that merge names as its authorisation. Any standing hold at this head
    refuses authorization. A new reviewed head, or an independent same-head disposition of every
    held point, lifts it.

    Both held shapes refuse and both escalate to the owner; :attr:`HeadReview.hold_reason`
    names them apart because they are different events to the reader. A ``merge_safe``
    standing beside the hold is a disagreement between verdicts, including two
    recorded under one identity. A hold with none beside
    it is the ordinary outcome of a cold review that holds, and reporting that as a
    disagreement would invent a second verdict.

    One head read supplies both the standing holds and any pass beside them.

    No ``try/except`` on purpose — unlike :func:`record_mergeable_notified`,
    where degrading to empty means "stay quiet", here it would mean "no hold,
    go ahead and merge", so a DB hiccup would merge over a hold. The caller's
    existing handler logs and skips the PR for the tick, and the next tick
    retries — the safe direction. :func:`has_independent_cold_review` above
    behaves the same way.
    """
    from teatree.core.models.review_verdict import ReviewVerdict

    at_head = ReviewVerdict.objects.verdicts_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    holds = ReviewVerdict.objects.unreconciled_holds_at(slug=slug, pr_id=pr_id, head_sha=head_sha, at_head=at_head)
    standing = next((verdict for verdict in at_head if verdict.is_merge_safe()), None)
    authorizing = standing if not holds else None
    return HeadReview(
        held_verdicts=tuple(_verdict_ref(hold) for hold in holds),
        authorizing_verdict=None if authorizing is None else _verdict_ref(authorizing),
        standing_merge_safe=None if standing is None else _verdict_ref(standing),
    )


def _verdict_ref(verdict: "ReviewVerdict") -> tuple[int, str]:
    return int(verdict.pk), verdict.reviewer_identity_normalized or verdict.reviewer_identity


def pr_ticket_under_external_delivery(*, slug: str, pr_id: int, pr_url: str) -> bool:
    """True iff the PR's AUTHOR ticket carries a live external-delivery lease.

    The lease is stamped by ``workspace ticket <ISSUE_URL>`` on the author /
    delivery ticket keyed by the ISSUE-tracker URL — never on the PR URL. So the
    review-arm must ask whether the AUTHOR ticket that OWNS this PR holds the
    lease, resolved through the existing PR→author-ticket linkage
    (:func:`resolve_author_ticket`: ``PullRequest`` FK then
    ``Ticket.extra["prs"]``). A PR with no resolvable author ticket (the loop
    has not seen this delivery) is treated as unowned, so the loop arms the
    review as before.
    """
    from teatree.core.models.external_delivery import under_external_delivery

    ticket = resolve_author_ticket(slug=slug, pr_id=pr_id, pr_url=pr_url)
    return ticket is not None and under_external_delivery(ticket)


def record_mergeable_notified(*, pr: PrSummary, overlay: str) -> bool:
    """Record the mergeable-DM ledger row for *pr*'s head; return whether to DM.

    The :class:`MergeableNotified` ledger is the idempotency lock for the
    "mergeable, ready to request review" DM: the first sight of a head records a
    row and returns ``True`` (fire the DM); a re-tick on the same head finds the
    existing row and returns ``False`` (no re-DM). A new push (new head SHA)
    records a fresh row and re-fires exactly once. A ledger insert error degrades
    to ``False`` so a DB hiccup never crashes the tick — the caller falls back to
    a quiet skip.
    """
    from teatree.core.models.mergeable_notified import MergeableNotified

    try:
        row = MergeableNotified.record(
            slug=pr.slug,
            pr_id=pr.number,
            head_sha=pr.head_sha,
            pr_url=pr.url,
            overlay=overlay,
        )
    except Exception:
        logger.exception("pr_sweep failed to record mergeable-notified ledger for %s#%d", pr.slug, pr.number)
        return False
    return row is not None
