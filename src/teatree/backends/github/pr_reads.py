"""GitHub PR reads in the loop's vocabulary: the CI rollup word, the enriched search hit, the approval snapshot."""

import logging
import re
from collections.abc import Sequence
from typing import cast
from urllib.parse import quote, urlparse

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.ci_rollup import rollup_state
from teatree.backends.github.payloads import _GitHubPullRequestSummary, pr_open_state_from_payload, written_by_hand
from teatree.backends.github.pull_graphql import ROLLUP, pull_request, rollup_of
from teatree.backends.github.review_threads import count_unresolved_review_threads
from teatree.backends.types import dig
from teatree.core.backend_protocols import ApprovalState, PrOpenState
from teatree.core.intake.forge_payload import author_of
from teatree.core.modelkit.ci_queue import QUEUED_SINCE, github_queued_since
from teatree.core.review.standing_reviews import is_approval, is_draft, is_unreadable, review_state, standing_reviews
from teatree.types import RawAPIDict
from teatree.utils import git
from teatree.utils.run import CommandFailedError
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)

PR_URL_RE = re.compile(r"^/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pulls?/(?P<number>\d+)/?$")

_ENRICHMENT = (
    f"headRefOid baseRefOid headRefName headRepository {{ nameWithOwner }} mergeable mergeStateStatus {ROLLUP}"
)
_APPROVAL = (
    "reviewDecision baseRefName reviews(first: 100) { pageInfo { hasNextPage } nodes { author { login } state } }"
)


def pr_ref(pr_url: str) -> tuple[str, int] | None:
    match = PR_URL_RE.match(urlparse(pr_url).path)
    return None if match is None else (f"{match['owner']}/{match['repo']}", int(match["number"]))


def approval_count(reviews: object) -> int | None:
    """Standing approvals, one per reviewer's latest standing review; ``None`` when any review is unreadable."""
    if not isinstance(reviews, list):
        return None
    readable: list[RawAPIDict] = []
    for review in reviews:
        if not isinstance(review, dict) or not author_of(review):
            return None
        readable.append(review)
    standing = standing_reviews(readable).values()
    if any(is_unreadable(review) for review in standing):
        return None
    return sum(is_approval(review) for review in standing)


def _required_approval_count(*, repo: str, base_ref: str, token: str) -> int | None:
    try:
        rules = api_get(f"repos/{repo}/rules/branches/{quote(base_ref, safe='')}", token=token)
    except CommandFailedError:
        warn_throttled(
            logger, f"github-review-rules:{repo}:{base_ref}", "GitHub rules unreadable: %s %s", repo, base_ref
        )
        return None
    counts = [
        rule["parameters"].get("required_approving_review_count")
        for rule in (rules if isinstance(rules, list) else [])
        if isinstance(rule, dict) and rule.get("type") == "pull_request" and isinstance(rule.get("parameters"), dict)
    ]
    return max(counts) if counts and all(type(count) is int and count >= 0 for count in counts) else None


class ReviewerReads:
    @staticmethod
    def requested(pr: object, *, repo: str, pr_iid: int) -> list[str]:
        reviewers = pr.get("requested_reviewers") if isinstance(pr, dict) else None
        if not isinstance(reviewers, list):
            msg = f"Could not read requested reviewers for {repo}#{pr_iid}"
            raise TypeError(msg)
        return [login for item in reviewers if isinstance(item, dict) if isinstance(login := item.get("login"), str)]

    @staticmethod
    def engaged(requested: Sequence[str], reviews: list[RawAPIDict], *, by_hand: bool = False) -> list[str]:
        """The requested reviewers, then whoever reviewed: GitHub drops a reviewer from the request once they review."""
        names = list(dict.fromkeys(requested))
        for review in reviews:
            if is_draft(review):
                continue
            login = dig(review, "user", "login")
            if not review_state(review) or is_unreadable(review) or not isinstance(login, str) or not login.strip():
                msg = "GitHub did not name the review state and reviewer"
                raise ValueError(msg)
            if (not by_hand or written_by_hand(review)) and login not in names:
                names.append(login)
        return names


def enrich_pr_pipeline(hit: RawAPIDict, *, token: str) -> RawAPIDict:
    """Fold the head sha and the CI word into a search hit; an unread PR keeps the raw hit so the gap shows."""
    html_url = hit.get("html_url")
    ref = pr_ref(html_url) if isinstance(html_url, str) else None
    detail = None if ref is None else pull_request(*ref, _ENRICHMENT, token=token)
    if ref is None or detail is None:
        if ref is not None:
            warn_throttled(logger, f"github-pr-enrich:{ref[0]}", "PR %s#%s unread: CI state unknown", *ref)
        return hit
    enriched: RawAPIDict = dict(hit)
    if isinstance(head := detail.get("headRefOid"), str) and head:
        enriched["sha"] = head
    if isinstance(base := detail.get("baseRefOid"), str) and base:
        enriched["base_sha"] = base
    enriched["source_branch"] = detail.get("headRefName")
    enriched["head"] = {"repo": {"full_name": dig(detail, "headRepository", "nameWithOwner")}, "sha": head}
    commits = dig(detail, "commits", "nodes")
    commit = dig(commits[-1], "commit", "oid") if isinstance(commits, list) and commits else None
    checks = rollup_of(detail)
    enriched["status_check_rollup"] = {
        "state": rollup_state(checks),
        "sha": commit,
        QUEUED_SINCE: github_queued_since(checks or []),
    }
    # Raw-payload consumers only: the scanner reads mergeable_state as a pipeline word.
    enriched["mergeable"] = detail.get("mergeable")
    enriched["merge_state_status"] = detail.get("mergeStateStatus")
    return enriched


def approval_state(*, repo: str, pr_iid: int, token: str) -> ApprovalState:
    """GitHub's aggregate decision: ``APPROVED`` means every required review is in; any unread part fails closed."""
    data = pull_request(repo, pr_iid, _APPROVAL, token=token) or {}
    nodes = dig(data, "reviews", "nodes") if dig(data, "reviews", "pageInfo", "hasNextPage") is False else None
    count = approval_count(nodes)
    base_ref = data.get("baseRefName")
    required = (
        _required_approval_count(repo=repo, base_ref=base_ref, token=token) if isinstance(base_ref, str) else None
    )
    unresolved = count_unresolved_review_threads(repo=repo, pr_iid=pr_iid, token=token)
    if unresolved is None:
        warn_throttled(
            logger, f"github-threads:{repo}#{pr_iid}", "threads unread for %s#%s: failing closed", repo, pr_iid
        )
    state = ApprovalState(
        approvals_left=0 if str(data.get("reviewDecision") or "").upper() == "APPROVED" else 1,
        approved_by=[],
        unresolved_resolvable=1 if unresolved is None else unresolved,
    )
    if count is not None:
        state["count"] = count
    if data:
        state["changes_requested"] = str(data.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED"
    if required is not None:
        state["required"] = required
    return state


def _pull(pr_url: str, *, token: str) -> object:
    ref = pr_ref(pr_url)
    return None if ref is None else api_get(f"repos/{ref[0]}/pulls/{ref[1]}", token=token)


def pr_open_state(*, pr_url: str, token: str) -> PrOpenState:
    """Any failure is ``UNKNOWN``, so the orphan sweep never reaps a live review on doubt."""
    try:
        return pr_open_state_from_payload(_pull(pr_url, token=token))
    except Exception:  # noqa: BLE001 — fail open: any failure must NOT reap a live review.
        return PrOpenState.UNKNOWN


def pr_author(*, pr_url: str, token: str) -> str:
    """``""`` when unresolved, which the reaction scanners read as not provably self."""
    try:
        pr = _pull(pr_url, token=token)
    except Exception:  # noqa: BLE001 — fail safe: an unresolved author must skip the reaction.
        return ""
    user = cast("_GitHubPullRequestSummary", pr).get("user") if isinstance(pr, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else ""


def pr_url_for_branch(*, repo: str, branch: str, token: str, state: str = "open") -> str | None:
    """The PR in *state* whose head is *branch*: the url, ``""`` for none, ``None`` when unknown, never on doubt."""
    slug = git.remote_slug(repo=repo) if branch else ""
    owner = slug.partition("/")[0]
    if not owner:
        return None
    try:
        pulls = api_get_paginated(
            f"repos/{slug}/pulls?state={state}&head={owner}:{quote(branch, safe='')}", token=token, strict=True
        )
    except Exception:  # noqa: BLE001 — fail closed: an unread probe must never read as absence.
        return None
    if not pulls:
        return ""
    urls = [pull.get("html_url") for pull in pulls]
    return cast("str", urls[0]) if all(isinstance(url, str) and url.strip() for url in urls) else None
