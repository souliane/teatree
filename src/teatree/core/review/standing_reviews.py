"""Submitted reviews that remain in force until the same reviewer replaces them."""

from collections.abc import Iterable

from teatree.core.intake.forge_payload import author_of
from teatree.git_sha import is_full_git_sha
from teatree.types import RawAPIDict

STANDING_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
_DRAFT_STATE = "PENDING"
_VERDICT_KEEPING_STATES = frozenset({_DRAFT_STATE, "COMMENTED"})


def review_state(review: RawAPIDict) -> str:
    return str(review.get("state") or "").upper()


def is_approval(review: RawAPIDict) -> bool:
    return review_state(review) == "APPROVED"


def is_change_request(review: RawAPIDict) -> bool:
    return review_state(review) == "CHANGES_REQUESTED"


def is_dismissal(review: RawAPIDict) -> bool:
    return review_state(review) == "DISMISSED"


def is_draft(review: RawAPIDict) -> bool:
    return review_state(review) == _DRAFT_STATE


def is_unreadable(review: RawAPIDict) -> bool:
    return "state" in review and review_state(review) not in STANDING_REVIEW_STATES | _VERDICT_KEEPING_STATES


def standing_reviews(reviews: Iterable[RawAPIDict]) -> dict[str, RawAPIDict]:
    return {
        login: review
        for review in reviews
        if (review_state(review) in STANDING_REVIEW_STATES or is_unreadable(review))
        and ((login := author_of(review).casefold()) or is_approval(review))
    }


def review_covers_head(review: RawAPIDict, head: str) -> bool | None:
    commit = review.get("commit_id")
    if isinstance(commit, str) and is_full_git_sha(commit) and is_full_git_sha(head):
        return commit == head
    return None
