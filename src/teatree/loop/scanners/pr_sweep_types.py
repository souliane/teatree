"""Leaf data types + check-name constants for the PR-sweep scanner.

Held in a dependency-free leaf module so both the scanner core
(:mod:`teatree.loop.scanners.pr_sweep`) and the decision predicates
(:mod:`teatree.loop.scanners.pr_sweep_decision`) can import them without a
circular edge. ``pr_sweep`` re-exports every name here, so existing
``from teatree.loop.scanners.pr_sweep import PrSummary`` call sites are
unaffected.
"""

from dataclasses import dataclass

from teatree.core.review.pr_next_action import UNKNOWN

# GitLab aggregates every required job into ONE pipeline status, so a red MR there
# has no per-check name to report. This stands in as the failing-required name the
# cross-PR report renders.
GITLAB_PIPELINE_CHECK_NAME = "pipeline"

# The flag reason a colleague-facing own PR carries when it is green, clean,
# and up-to-date but has no actionable CLEAR: the sweep cannot auto-merge it
# (a colleague review is the gate) so it DMs the user "mergeable, ready to
# request review" once per head. Shared between the scanner (the signal /
# ledger trigger) and the Slack notifier (the friendly DM text) so the two
# can never drift.
MERGEABLE_AWAITING_REVIEW_REASON = "mergeable_awaiting_review"

# The reason a PR carries when a CLEAR for it EXISTS but cannot authorise the live head
# (issued against a since-superseded tree, or missing a load-bearing field). Distinct
# from the no-CLEAR reasons on purpose: an absent authorisation is no verdict about
# review, and a CLEAR that exists can be re-issued. Owner-audience — see
# ``OWNER_ESCALATION_FLAG_REASONS`` in ``pr_sweep_adapters``.
CLEAR_PRESENT_UNUSABLE_REASON = "clear_present_unusable"

# The reason a PR carries when a HOLD remains active at its live head
# AND a non-stale ``merge_safe`` stands beside it, even under the same identity.
# Recording order cannot lift the hold, so the autonomous no-CLEAR merge refuses
# and reports the disagreement. Owner-audience — see ``OWNER_ESCALATION_FLAG_REASONS`` in
# ``pr_sweep_adapters``.
CONTESTED_HOLD_REASON = "contested_hold_at_head"

# The same refusal where NO merge_safe stands beside the hold — the ordinary outcome
# of every cold review that holds, and the far more common shape (68 hold-only vs 15
# contested head-groups over the last 400 recorded verdicts). Nothing is in dispute:
# the auto-merge simply has no authorisation. Reported under its own reason so the
# owner DM cannot claim two verdicts disagreed where there is one. Escalates
# to the owner exactly like the contested case — only the wording differs.
HOLD_AT_HEAD_REASON = "hold_at_head"

# Owner-audience (``OWNER_ESCALATION_FLAG_REASONS``): no ticket owns the PR, so no ticket-scoped gate binds.
NO_OWNING_TICKET_REASON = "no_owning_ticket"


@dataclass(frozen=True, slots=True)
class PrSummary:
    """Decoded subset of a merge request's forge payload the sweep needs.

    ``author`` is the author's forge login; it scopes the loop's auto-review-arm to
    PRs the user authored so a colleague's open PR in a watched repo is never
    auto-scheduled for review. Empty when the payload omits the author —
    treated as "not ours".
    """

    slug: str
    number: int
    head_sha: str
    is_draft: bool
    has_changes_requested: bool
    url: str = ""
    title: str = ""
    created_at: str = ""
    updated_at: str = ""
    approvals: str = UNKNOWN
    approval_count: int | None = None
    unresolved_threads: int | None = None
    is_conflicted: bool = False
    behind_main: bool = False
    author: str = ""
    # Tri-state head-branch provenance: True = same-repo branch (trusted),
    # False = fork / cross-repo (holds for human approval), None = the forge did not
    # report it ⇒ fail closed to the identity+visibility author check.
    same_repo: bool | None = None
    # The forge this summary was READ from, carried so every downstream live-forge
    # read (`PrRef`) binds the same transport the listing used. A bare slug carries
    # no host, so re-deriving it per read is what let an MR be probed on the wrong forge.
    host_kind: str = "gitlab"
    login: str = ""


@dataclass(frozen=True, slots=True)
class HeadReview:
    """What the recorded cold-review verdicts say about one PR head.

    ``held_verdicts`` are the non-stale standing HOLDs, as
    ``(row id, normalised reviewer identity)`` pairs — a non-empty tuple is what
    refuses the autonomous no-CLEAR merge. ``authorizing_verdict`` is what a merge
    records as its authorisation, so a standing hold leaves it empty.
    ``standing_merge_safe`` is the PASS standing beside a hold, which names a
    disagreement without authorizing a merge.
    """

    held_verdicts: tuple[tuple[int, str], ...] = ()
    authorizing_verdict: tuple[int, str] | None = None
    standing_merge_safe: tuple[int, str] | None = None

    @property
    def hold_reason(self) -> str:
        """The flag reason for a held head — read only when something is holding."""
        return CONTESTED_HOLD_REASON if self.standing_merge_safe else HOLD_AT_HEAD_REASON

    @property
    def hold_detail(self) -> str:
        """The verdicts behind the flag, named so the owner DM need not assert them."""
        holding = ", ".join(f"#{row_id} {reviewer}" for row_id, reviewer in self.held_verdicts)
        if self.standing_merge_safe is None:
            return f"holding: {holding}"
        row_id, reviewer = self.standing_merge_safe
        return f"holding: {holding}; merge_safe: #{row_id} {reviewer}"


@dataclass(frozen=True, slots=True)
class MergeAttempt:
    """The scanner's per-PR decision plus any merge outcome.

    ``failing_required`` and ``base_current`` are the CI facts the decision was
    made on, carried out to the emitted signal so a CROSS-PR comparison
    can ask a question about the SET without re-listing and re-classifying every
    PR. Empty / ``True`` on any path that never reached the CI gate.

    ``held_verdicts`` / ``authorizing_verdict`` are the ``(row id, reviewer)`` pairs
    behind a held refusal and the verdict a merge actually relied on: a
    bare ``solo_overlay_no_clear`` records that no CLEAR existed but not what was
    relied on instead, which is unanswerable after the fact from the signal alone. A
    HELD attempt merged nothing, so there it carries the PASS standing beside the hold.
    """

    slug: str
    pr_id: int
    decision: str
    merged: bool = False
    merged_sha: str = ""
    reason: str = ""
    url: str = ""
    review_dispatched: bool = False
    failing_required: tuple[str, ...] = ()
    base_current: bool = True
    held_verdicts: tuple[tuple[int, str], ...] = ()
    authorizing_verdict: tuple[int, str] | None = None


@dataclass(frozen=True, slots=True)
class BoundMergeResult:
    """The outcome of :meth:`PrApiClient.merge_pr_bound`.

    Replaces the former ``(ok, sha)`` tuple, whose failure slot carried nothing —
    both forge adapters caught ``MergePreconditionError`` and discarded ``str(exc)``,
    so every refusal (a stale rubric, a moved head, a policy hold) surfaced as the
    same opaque ``solo_overlay_gh_fallback_failed`` label. ``refusal`` carries that
    text through to the scanner's ``MergeAttempt.reason``.
    """

    merged: bool
    merged_sha: str = ""
    refusal: str = ""
    waiting: bool = False


def awaiting_critic_attempt(pr: PrSummary, *, reason: str) -> MergeAttempt:
    return MergeAttempt(slug=pr.slug, pr_id=pr.number, decision="waiting_on_critic", reason=reason, url=pr.url)


def blocked_merge_attempt(pr: PrSummary, *, reason_prefix: str, refusal: str) -> MergeAttempt:
    """A ``"blocked"`` :class:`MergeAttempt` naming *refusal*'s cause, or bare *reason_prefix* when empty.

    Only *refusal*'s first line is kept so a multi-line ``MergePreconditionError``
    message never lands raw in a ``ScanSignal`` payload.
    """
    reason = f"{reason_prefix}: {refusal.splitlines()[0]}" if refusal else reason_prefix
    return MergeAttempt(slug=pr.slug, pr_id=pr.number, decision="blocked", reason=reason)


def skip_attempt(pr: PrSummary, *, reason: str) -> MergeAttempt:
    return MergeAttempt(slug=pr.slug, pr_id=pr.number, decision="skip", reason=reason, url=pr.url)
