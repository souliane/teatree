"""GitHub payload shapes and the pure parsers that map them to teatree's enums; the I/O lives in ``api``."""

from typing import TypedDict, cast

from teatree.core.backend_protocols import PrOpenState, ReviewState
from teatree.core.intake.forge_payload import author_of
from teatree.core.review.posted_threads import REVIEW_MARKER_PREFIX, machine_written
from teatree.core.review.standing_reviews import (
    is_approval,
    is_dismissal,
    is_draft,
    is_unreadable,
    review_state,
    standing_reviews,
)
from teatree.types import RawAPIDict


class _GitHubUser(TypedDict, total=False):
    """Subset of the GitHub ``/user`` response that teatree reads."""

    login: str


class _GitHubPullRequestSummary(TypedDict, total=False):
    """Subset of the GitHub PR response read for the review state lookup."""

    requested_reviewers: list[_GitHubUser]
    state: str
    merged: bool
    user: _GitHubUser


def latest_review_state_from_reviews(reviews: object, reviewer: str) -> ReviewState | None:
    """Return the standing verdict, or a pending draft if the reviewer has never submitted a verdict."""
    if not isinstance(reviews, list) or not (login := reviewer.strip().casefold()):
        return None
    entries = [review for review in reviews if isinstance(review, dict)]
    if standing := standing_reviews(entries).get(login):
        if is_unreadable(standing):
            msg = f"{reviewer}'s latest is an unreadable review: {review_state(standing) or 'no state'}"
            raise ValueError(msg)
        return ReviewState(review_state(standing).lower())
    if any(is_draft(review) and author_of(review).casefold() == login for review in entries):
        return ReviewState.PENDING
    return None


def written_by_hand(review: RawAPIDict) -> bool:
    """A review no tool or factory wrote: no stamp nor our review's marker, and not a bare approval like ours."""
    body = review.get("body")
    if not isinstance(body, str):
        msg = "GitHub did not provide a readable review body"
        raise TypeError(msg)
    if (is_approval(review) or is_dismissal(review)) and not body.strip():
        return False
    return not machine_written(body) and REVIEW_MARKER_PREFIX not in body


def pr_open_state_from_payload(pr: object) -> PrOpenState:
    """Map a GitHub PR payload to a :class:`PrOpenState`.

    ``state=="open"`` → OPEN; ``merged is True`` → MERGED; ``state=="closed"``
    without ``merged`` → CLOSED. Any non-dict or unrecognised shape →
    ``UNKNOWN`` so the orphan sweep fails open.
    """
    if not isinstance(pr, dict):
        return PrOpenState.UNKNOWN
    summary = cast("_GitHubPullRequestSummary", pr)
    if summary.get("state") == "open":
        return PrOpenState.OPEN
    if summary.get("merged") is True:
        return PrOpenState.MERGED
    if summary.get("state") == "closed":
        return PrOpenState.CLOSED
    return PrOpenState.UNKNOWN


def reviewer_is_requested(pr: object, reviewer: str) -> bool:
    """Return True iff *reviewer* appears on the PR's ``requested_reviewers``."""
    if not isinstance(pr, dict):
        return False
    requested = cast("_GitHubPullRequestSummary", pr).get("requested_reviewers")
    if not isinstance(requested, list):
        return False
    return any(isinstance(entry, dict) and entry.get("login") == reviewer for entry in requested)
