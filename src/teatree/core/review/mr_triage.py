"""The pure MR-triage decision core: MR facts in, exactly one triage action out.

No I/O — no forge call, no Slack post, no clock. Every input arrives
on :class:`MrFacts` (the caller does the reading and the arithmetic) and the only
output is a :class:`TriageVerdict`, so the policy is testable as a table and the
transport layer owns nothing but transport.

:data:`_LADDER` is the policy, first match wins. Order is load-bearing: red CI
outranks EVERY other rung, a draft and a factory-reviewed repo included, because
every merge request owes green CI whatever else is true of it — so a red draft
reports :attr:`TriageAction.FIX_CI` rather than sitting broken in silence, and a
red factory-reviewed MR does too. Below red CI a draft leaves triage entirely, the
factory's own review answers for everything social (such a repo owes no review request),
and the repo-fit escalation plus the work-group hold outrank both the
review-request and the nag rungs, so an MR whose disposition needs a judgement
call — or whose siblings are not ready — is never auto-pinged.
A fact set matching no rung falls to :attr:`TriageAction.ASK_OWNER` — the ladder
has no silent no-op, so an MR can never be dropped by a gap in the policy.

Our own merge request is chased whatever its age unless it is a draft. When a
requested review is owed a reminder is :func:`teatree.core.review.review_channel.reask_gap`,
the one home of the review-channel cadence; the ladder only reads it.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from teatree.core.review.nag_owed import NagDecision, NagVerdict
from teatree.core.review.review_channel import ReminderSchedule, reask_gap

HEDGED_REVIEW_REQUEST_NOTE = "The author is unsure whether this change is needed."


class RepoOwner(StrEnum):
    """Which review-cadence class a repo belongs to.

    Each repository declares its reminder cadence; an undeclared path uses the slower one.
    """

    ENGINEERING = "engineering"
    DEVOPS = "devops"
    UNLISTED = "unlisted"

    @property
    def patient(self) -> bool:
        return self is not RepoOwner.ENGINEERING


class CiState(StrEnum):
    """The MR's required-checks verdict, plus the honest "we did not read it" state.

    UNKNOWN is not a failure and not a pass: it is what a bounded enrichment pass
    leaves behind when it did not reach this MR. It never dispatches a CI fix, and
    it never satisfies a rung that needs a confirmed green.
    """

    GREEN = "green"
    PENDING = "pending"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ReviewRequestState(StrEnum):
    """Whether anyone has been asked to review — tri-state, defaulting to UNKNOWN.

    NONE and REQUESTED select the two social rungs; UNKNOWN selects neither, so an
    unresolved review-request signal surfaces as an owner question instead of a
    guess in either direction.
    """

    UNKNOWN = "unknown"
    NONE = "none"
    REQUESTED = "requested"


class TriageAction(StrEnum):
    NONE = "none"
    FIX_CI = "fix_ci"
    FLAG_STACKED_ON_UNREVIEWED_BASE = "flag_stacked_on_unreviewed_base"
    ESCALATE_MODEL = "escalate_model"
    WAIT = "wait"
    REQUEST_REVIEW = "request_review"
    GROUP_PING = "group_ping"
    ASK_OWNER = "ask_owner"


class TriageReason(StrEnum):
    """Which rung fired.

    Several rungs share one :class:`TriageAction` — three of them answer
    :attr:`TriageAction.WAIT` alone — so the reason, never the action, is what
    tells a work-group hold from a pipeline still running or a nag window still
    open.
    """

    DRAFT = "draft"
    CI_FAILED = "ci_failed"
    FACTORY_REVIEWED = "factory_reviewed"
    STACKED_ON_UNREVIEWED_BASE = "stacked_on_unreviewed_base"
    REPO_FIT = "repo_fit"
    WORK_GROUP_NOT_READY = "work_group_not_ready"
    CI_NOT_GREEN = "ci_not_green"
    READY_FOR_REVIEW = "ready_for_review"
    APPROVED = "approved"
    REMINDER_HELD = "reminder_held"
    REMINDER_EXHAUSTED = "reminder_exhausted"
    WITHIN_NAG_INTERVAL = "within_nag_interval"
    NAG_INTERVAL_EXCEEDED = "nag_interval_exceeded"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True, slots=True)
class MrFacts:
    """Everything the ladder is allowed to know about one MR.

    Defaults are the fail-safe end of each axis: an un-populated fact set is
    ``UNKNOWN`` CI, ``UNKNOWN`` review-request and the patient repo owner, so a
    caller that forgets to fill a field gets an owner question rather than a
    confident wrong action.

    ``repo_fit_tripwire``, ``work_group`` and ``work_group_unready_members`` are
    pre-computed by the caller: the core stays free of content analysis and of
    any cross-MR query, and carries only the resulting key and count.

    ``by_factory`` is likewise pre-computed — from the repository's declared
    :func:`~teatree.core.review.review_route.review_route_for_slug`. It defaults
    False, so a caller that never resolved it triages the MR normally rather
    than silently skipping its review request.
    """

    url: str = ""
    repo_owner: RepoOwner = RepoOwner.DEVOPS
    draft: bool = False
    by_factory: bool = False
    ci: CiState = CiState.UNKNOWN
    review_request: ReviewRequestState = ReviewRequestState.UNKNOWN
    approved: bool = False
    idle_since_review_requested: dt.timedelta = dt.timedelta()
    reminder: NagDecision | None = None
    schedule: ReminderSchedule | None = None
    observed_at: dt.datetime | None = None
    target_branch: str = ""
    repo_default_branch: str = ""
    base_review_request: ReviewRequestState = ReviewRequestState.UNKNOWN
    repo_fit_tripwire: str = ""
    work_group: str = ""
    work_group_unready_members: int = 0
    author_unsure: bool = False

    @property
    def targets_repo_default(self) -> bool:
        return self.target_branch == self.repo_default_branch


@dataclass(frozen=True, slots=True)
class TriageVerdict:
    """One action, the rung that produced it, and the rung's own free-text payload.

    ``detail`` is whatever the firing rung needs to hand its consumer — the
    tripwire text, the work-group key, the author's hedge — never a rendered
    message for a specific transport.
    """

    action: TriageAction
    reason: TriageReason
    detail: str = ""


type _Rung = Callable[[MrFacts], TriageVerdict | None]


def _draft_rung(facts: MrFacts) -> TriageVerdict | None:
    if not facts.draft:
        return None
    return TriageVerdict(action=TriageAction.NONE, reason=TriageReason.DRAFT)


def _failed_ci_rung(facts: MrFacts) -> TriageVerdict | None:
    if facts.ci is not CiState.FAILED:
        return None
    return TriageVerdict(action=TriageAction.FIX_CI, reason=TriageReason.CI_FAILED)


def _factory_reviewed_rung(facts: MrFacts) -> TriageVerdict | None:
    if not facts.by_factory:
        return None
    return TriageVerdict(action=TriageAction.NONE, reason=TriageReason.FACTORY_REVIEWED)


def _stacked_base_rung(facts: MrFacts) -> TriageVerdict | None:
    if facts.targets_repo_default or facts.base_review_request is not ReviewRequestState.NONE:
        return None
    return TriageVerdict(
        action=TriageAction.FLAG_STACKED_ON_UNREVIEWED_BASE,
        reason=TriageReason.STACKED_ON_UNREVIEWED_BASE,
        detail=facts.target_branch,
    )


def _repo_fit_rung(facts: MrFacts) -> TriageVerdict | None:
    if not facts.repo_fit_tripwire:
        return None
    return TriageVerdict(
        action=TriageAction.ESCALATE_MODEL,
        reason=TriageReason.REPO_FIT,
        detail=facts.repo_fit_tripwire,
    )


def _work_group_rung(facts: MrFacts) -> TriageVerdict | None:
    """Hold a member whose work group still has an unready sibling.

    A unit of work that arrived as three merge requests is reviewed as three or
    not at all, so the whole group waits together: releasing this one now hands a
    reviewer a fragment and interrupts them again as each sibling lands.
    """
    if not facts.work_group or facts.work_group_unready_members < 1:
        return None
    return TriageVerdict(
        action=TriageAction.WAIT,
        reason=TriageReason.WORK_GROUP_NOT_READY,
        detail=facts.work_group,
    )


def _unrequested_rung(facts: MrFacts) -> TriageVerdict | None:
    if facts.review_request is not ReviewRequestState.NONE:
        return None
    if facts.ci is not CiState.GREEN:
        return TriageVerdict(action=TriageAction.WAIT, reason=TriageReason.CI_NOT_GREEN)
    return TriageVerdict(
        action=TriageAction.REQUEST_REVIEW,
        reason=TriageReason.READY_FOR_REVIEW,
        detail=HEDGED_REVIEW_REQUEST_NOTE if facts.author_unsure else "",
    )


def _requested_rung(facts: MrFacts) -> TriageVerdict | None:
    if facts.review_request is not ReviewRequestState.REQUESTED:
        return None
    if facts.approved or (facts.reminder is not None and facts.reminder.verdict is NagVerdict.APPROVED):
        return TriageVerdict(action=TriageAction.NONE, reason=TriageReason.APPROVED)
    if facts.reminder is not None and not facts.reminder.owed:
        return TriageVerdict(
            action=TriageAction.NONE,
            reason=TriageReason.REMINDER_HELD,
            detail=facts.reminder.reason or facts.reminder.verdict,
        )
    if facts.schedule is not None and facts.observed_at is not None:
        if facts.schedule.exhausted:
            return TriageVerdict(action=TriageAction.WAIT, reason=TriageReason.REMINDER_EXHAUSTED)
        waiting = facts.observed_at < facts.schedule.due_at
    else:
        waiting = facts.idle_since_review_requested < reask_gap(0, patient=facts.repo_owner.patient)
    if waiting:
        return TriageVerdict(action=TriageAction.WAIT, reason=TriageReason.WITHIN_NAG_INTERVAL)
    return TriageVerdict(action=TriageAction.GROUP_PING, reason=TriageReason.NAG_INTERVAL_EXCEEDED)


_LADDER: tuple[_Rung, ...] = (
    _failed_ci_rung,
    _draft_rung,
    _factory_reviewed_rung,
    _stacked_base_rung,
    _repo_fit_rung,
    _work_group_rung,
    _unrequested_rung,
    _requested_rung,
)


def triage(facts: MrFacts) -> TriageVerdict:
    """Walk :data:`_LADDER` in order and return the first rung that fires."""
    for rung in _LADDER:
        verdict = rung(facts)
        if verdict is not None:
            return verdict
    return TriageVerdict(action=TriageAction.ASK_OWNER, reason=TriageReason.INDETERMINATE)
