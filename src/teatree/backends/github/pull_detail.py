"""A GitHub pull request in the shape the merge gates and the receipts read, for the writer and the worker alike.

The gates read one ``detail`` across both forges (GitLab's merge request fields), so GitHub's pull request answers
in it once here; approvals at the head are the reviews whose latest word per reviewer approves exactly that commit.
"""

from dataclasses import dataclass
from typing import cast

from teatree.core.intake.forge_payload import author_of, login_of
from teatree.core.publishing.forge_head import HeadVote
from teatree.core.review.forge_actors import forge_user_type
from teatree.core.review.standing_reviews import is_approval, is_change_request, review_covers_head, standing_reviews
from teatree.types import RawAPIDict

_STATES = {"open": "opened", "closed": "closed"}


def _part(pull: RawAPIDict, key: str) -> RawAPIDict:
    value = pull.get(key)
    return cast("RawAPIDict", value) if isinstance(value, dict) else {}


def account_of(entry: RawAPIDict) -> RawAPIDict:
    """The account that wrote *entry*, spelled as the readers of both forges take it."""
    user = _part(entry, "user")
    kind = str(user.get("type") or "")
    return {"username": login_of(user), "type": kind, "bot": kind == "Bot"}


def pull_detail(pull: RawAPIDict) -> RawAPIDict:
    state = "merged" if pull.get("merged") is True else _STATES.get(str(pull.get("state") or ""), "closed")
    return {
        "state": state,
        "draft": pull.get("draft") is True,
        "sha": str(_part(pull, "head").get("sha") or ""),
        "source_branch": str(_part(pull, "head").get("ref") or ""),
        "target_branch": str(_part(pull, "base").get("ref") or ""),
        "author": account_of(pull),
        "title": pull.get("title"),
        "description": pull.get("body") or "",
        "web_url": str(pull.get("html_url") or ""),
        "created_at": pull.get("created_at"),
        "merged_at": pull.get("merged_at"),
    }


#: The reviewers GitHub lets write the repository: an approval counts, and a change request holds, only from them.
WRITE_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


@dataclass(frozen=True, slots=True)
class HeadReviews:
    """By each standing review of a reviewer who can write the repository: who approved the head, who wants changes."""

    approvers: frozenset[str]
    change_requesters: frozenset[str]


def head_reviews(reviews: list[RawAPIDict], head: str) -> HeadReviews:
    writers = {
        login: review
        for login, review in standing_reviews(reviews).items()
        if login and review.get("author_association") in WRITE_ASSOCIATIONS
    }
    return HeadReviews(
        frozenset(approvers_at_head(list(writers.values()), head)),
        frozenset(login for login, review in writers.items() if is_change_request(review)),
    )


def approvers_at_head(reviews: list[RawAPIDict], head: str) -> set[str]:
    """The case-folded logins whose standing review approves *head* itself."""
    return {vote.login for vote in votes_at_head(reviews, head) if vote.login and vote.current}


def votes_at_head(reviews: list[RawAPIDict], head: str) -> tuple[HeadVote, ...]:
    bots = bot_reviewers(reviews)
    return tuple(
        HeadVote(login, review_covers_head(review, head) if login else None, login in bots)
        for login, review in standing_reviews(reviews).items()
        if is_approval(review)
    )


def bot_reviewers(reviews: list[RawAPIDict]) -> set[str]:
    return {
        login.casefold()
        for review in reviews
        if forge_user_type(review).casefold() == "bot" and (login := author_of(review))
    }
