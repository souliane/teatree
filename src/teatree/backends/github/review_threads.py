"""Read the review conversations GitHub uses for merge decisions.

A missing resolution or incomplete page makes the count unknown. The discussion
list also carries the opening comment and its author so a reviewer can recognize
an existing finding, and each submitted review's body: GitHub's summary note, the
only place a finding with no line or off the diff is said, with nothing to resolve.
"""

from collections.abc import Sequence

from teatree.backends.github.api import api_get_paginated, api_graphql
from teatree.backends.types import dig
from teatree.core.review.standing_reviews import is_draft
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

_QUERY = """\
query($owner: String!, $name: String!, $number: Int!, $after: String) {
    repository(owner: $owner, name: $name) {
        pullRequest(number: $number) {
            reviewThreads(first: 100, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                    id isResolved
                    comments(first: 1) { nodes { body url path line author { username: login type: __typename } } }
                }
            }
        }
    }
}"""

#: A PR past this many pages is unreadable, never read short and reported low.
_MAX_PAGES = 20


def _page(*, repo: str, pr_iid: int, after: str | None, token: str) -> tuple[Sequence[object], str | None] | None:
    """``(nodes, next cursor)``; a next page with no usable cursor is unreadable, not a last page."""
    owner, _, name = repo.partition("/")
    if not owner or not name:
        return None
    variables: RawAPIDict = {"owner": owner, "name": name, "number": pr_iid, "after": after}
    try:
        payload = api_graphql(_QUERY, variables, token=token)
    except CommandFailedError:
        return None
    threads = dig(payload, "data", "repository", "pullRequest", "reviewThreads")
    nodes = dig(threads, "nodes")
    more = dig(threads, "pageInfo", "hasNextPage")
    if payload.get("errors") or not isinstance(nodes, list) or not isinstance(more, bool):
        return None
    if not more:
        return nodes, None
    cursor = dig(threads, "pageInfo", "endCursor")
    return (nodes, cursor) if isinstance(cursor, str) and cursor.strip() else None


def _walk(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict] | None:
    """Read each thread exactly once, with an explicit resolution state and final page."""
    nodes: dict[str, RawAPIDict] = {}
    cursors: set[str] = set()
    after: str | None = None
    for _ in range(_MAX_PAGES):
        page = _page(repo=repo, pr_iid=pr_iid, after=after, token=token)
        if page is None:
            return None
        for node in page[0]:
            key = dig(node, "id")
            if not isinstance(node, dict) or not isinstance(key, str) or not key.strip() or key in nodes:
                return None
            if not isinstance(node.get("isResolved"), bool):
                return None
            nodes[key] = node
        if (after := page[1]) is None:
            return list(nodes.values())
        if after in cursors:
            return None
        cursors.add(after)
    return None


def count_unresolved_review_threads(*, repo: str, pr_iid: int, token: str) -> int | None:
    """``None`` when the walk could not finish, so the approval snapshot fails closed instead of under-counting."""
    nodes = _walk(repo=repo, pr_iid=pr_iid, token=token)
    return None if nodes is None else sum(node["isResolved"] is False for node in nodes)


def list_review_threads(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict]:
    nodes = _walk(repo=repo, pr_iid=pr_iid, token=token)
    if nodes is None:
        msg = f"Cannot read the review threads of {repo}#{pr_iid}"
        raise RuntimeError(msg)
    threads: list[RawAPIDict] = []
    for node in nodes:
        comments = dig(node, "comments", "nodes")
        if not isinstance(comments, list) or any(not isinstance(dig(note, "body"), str) for note in comments):
            msg = "Malformed review threads"
            raise TypeError(msg)
        threads.append({"id": node.get("id"), "isResolved": node.get("isResolved"), "notes": comments})
    return [*threads, *_review_bodies(repo=repo, pr_iid=pr_iid, token=token)]


def _review_bodies(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict]:
    reviews = api_get_paginated(f"repos/{repo}/pulls/{pr_iid}/reviews?per_page=100", token=token, strict=True)
    if any(not isinstance(review, dict) for review in reviews):
        msg = "Malformed pull request reviews"
        raise TypeError(msg)
    return [
        {
            "id": f"review-{review.get('id')}",
            "isResolved": True,
            "notes": [
                {
                    "body": body,
                    "url": str(review.get("html_url") or ""),
                    "author": {
                        "username": str(dig(review, "user", "login") or ""),
                        "type": dig(review, "user", "type"),
                    },
                }
            ],
        }
        for review in reviews
        if isinstance(body := review.get("body"), str) and body.strip() and not is_draft(review)
    ]
