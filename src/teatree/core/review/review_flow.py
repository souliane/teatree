"""The review of a merge request the factory did not write: one table from recorded facts to what is true.

Spec: ``docs/blueprint/review-flow.md``. No model, no forge and no Slack call lives here.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

from teatree.types import APPROVAL_CHECK_EMOJI

EYES: Final = "eyes"
QUESTION: Final = "question"
CHECK: Final = APPROVAL_CHECK_EMOJI
REVIEW_REACTIONS: Final[frozenset[str]] = frozenset({EYES, QUESTION, CHECK})


class ReviewState(StrEnum):
    SEEN = "seen"
    CLAIMED = "claimed"
    REVIEWING = "reviewing"
    RE_REVIEW = "re_review"
    COMMENTS_PENDING = "comments_pending"
    COMMENTS_POSTED = "comments_posted"
    CHECKS_PENDING = "checks_pending"
    APPROVABLE = "approvable"
    APPROVED = "approved"
    MERGED_OR_CLOSED = "merged_or_closed"


class GitLabAction(StrEnum):
    NONE = "none"
    REVIEW = "review"
    REVIEW_DIFF = "review_diff"
    POST_BLOCKERS = "post_blockers"
    APPROVE = "approve"


@dataclass(frozen=True, slots=True)
class ReviewFacts:
    """What is recorded about one merge request; every count is of the review at the current head.

    *blockers_carried* counts the recorded blocking findings the forge shows as ours (``posted_threads.point_carried``).
    """

    ours: bool = False
    running: bool = False
    mr_open: bool = True
    merged: bool = False
    reviewed_at_head: bool = False
    reviewed_older_head: bool = False
    blockers: int = 0
    blockers_carried: int = 0
    held_without_blocker: bool = False
    checks_green: bool = True
    approved_at_head: bool = False
    approved_by_us: bool = False


@dataclass(frozen=True, slots=True)
class _Row:
    review_done: bool
    gitlab: GitLabAction


_S, _G = ReviewState, GitLabAction
REVIEW_TABLE: Final[Mapping[ReviewState, _Row]] = {
    _S.SEEN: _Row(review_done=False, gitlab=_G.NONE),
    _S.CLAIMED: _Row(review_done=False, gitlab=_G.REVIEW),
    _S.REVIEWING: _Row(review_done=False, gitlab=_G.NONE),
    _S.RE_REVIEW: _Row(review_done=False, gitlab=_G.REVIEW_DIFF),
    _S.COMMENTS_PENDING: _Row(review_done=False, gitlab=_G.POST_BLOCKERS),
    _S.COMMENTS_POSTED: _Row(review_done=True, gitlab=_G.NONE),
    _S.CHECKS_PENDING: _Row(review_done=True, gitlab=_G.NONE),
    _S.APPROVABLE: _Row(review_done=True, gitlab=_G.APPROVE),
    _S.APPROVED: _Row(review_done=True, gitlab=_G.NONE),
    _S.MERGED_OR_CLOSED: _Row(review_done=False, gitlab=_G.NONE),
}


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    state: ReviewState
    reactions: frozenset[str]
    gitlab: GitLabAction
    #: Approved at its head, or merged: nothing is left to wait for on this merge request.
    settled: bool = False

    @property
    def approve(self) -> bool:
        return self.gitlab is GitLabAction.APPROVE


def decide_review(facts: ReviewFacts) -> ReviewDecision:
    state = _state(facts)
    # The reactions follow the review whether or not the merge request is still open.
    reviewed = _state(replace(facts, mr_open=True))
    reactions = {
        EYES: REVIEW_TABLE[reviewed].review_done,
        QUESTION: reviewed is ReviewState.COMMENTS_POSTED,
        CHECK: facts.approved_at_head,
    }
    return ReviewDecision(
        state,
        frozenset(name for name, true in reactions.items() if true),
        REVIEW_TABLE[state].gitlab,
        settled=facts.approved_at_head or facts.merged,
    )


def true_of_message(decisions: Sequence[ReviewDecision]) -> frozenset[str]:
    """The review reactions true of a message naming these merge requests: true of each one of them.

    Eyes and question say "reviewed, waiting", so they are no longer true once every merge request is settled.
    """
    if not decisions:
        return frozenset()
    shared = frozenset.intersection(*(decision.reactions for decision in decisions))
    return shared - {EYES, QUESTION} if all(decision.settled for decision in decisions) else shared


def _state(facts: ReviewFacts) -> ReviewState:
    if not facts.ours:
        return ReviewState.SEEN
    if not facts.mr_open:
        return ReviewState.MERGED_OR_CLOSED
    if facts.reviewed_at_head:
        return _blocked(facts) if facts.blockers else _clean(facts)
    if facts.running:
        return ReviewState.REVIEWING
    return ReviewState.RE_REVIEW if facts.reviewed_older_head else ReviewState.CLAIMED


def _blocked(facts: ReviewFacts) -> ReviewState:
    every_blocker_is_on_the_forge = facts.blockers_carried >= facts.blockers
    return ReviewState.COMMENTS_POSTED if every_blocker_is_on_the_forge else ReviewState.COMMENTS_PENDING


def _clean(facts: ReviewFacts) -> ReviewState:
    if facts.held_without_blocker or not facts.checks_green:
        return ReviewState.CHECKS_PENDING
    return ReviewState.APPROVED if facts.approved_by_us else ReviewState.APPROVABLE
