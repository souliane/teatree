"""GitHub issue dependencies, cross-referencing issues and pull requests, and the commits on a ticket's branch.

A cross-reference is recorded for a mention from any repository by any author, so a colleague's pull request in
another repository is found. A link that is no issue raises, never reads as none.
"""

from collections.abc import Iterator
from urllib.parse import quote

from teatree.backends.github.api import api_get, api_get_paginated, api_graphql
from teatree.backends.github.call_failure import is_not_found
from teatree.backends.github.default_branch import default_branch_of
from teatree.backends.github.issue_refs import parse_issue_ref
from teatree.backends.github.pull_graphql import pull_request
from teatree.backends.types import dig
from teatree.types import RawAPIDict
from teatree.utils.close_keywords import closes_issue_url
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError
from teatree.utils.url_slug import pr_ref_from_url

_CONNECTED_PULL_FIELDS = "url title state mergedAt author { login } repository { nameWithOwner }"
_CONNECTED_EVENT = f"""
query($id: ID!) {{
  node(id: $id) {{
    ... on ConnectedEvent {{
      source {{ ... on PullRequest {{ {_CONNECTED_PULL_FIELDS} }} }}
      subject {{ ... on PullRequest {{ {_CONNECTED_PULL_FIELDS} }} }}
    }}
  }}
}}
"""


def closes_issue(body: str, *, issue_repo: str, number: str, pull_repo: str) -> bool:
    return closes_issue_url(
        body,
        issue_url=f"https://github.com/{issue_repo}/issues/{number}",
        request=PrRef(pull_repo, 0, "github", "github.com"),
    )


def _issue_path(issue_url: str) -> str:
    ref = parse_issue_ref(issue_url)
    if ref is None:
        msg = f"Not a GitHub issue URL: {issue_url}"
        raise ValueError(msg)
    repo, number = ref
    return f"repos/{repo}/issues/{number}"


def _connected_pulls(event: RawAPIDict, *, token: str) -> Iterator[RawAPIDict]:
    # REST identifies the event, while GraphQL names the issue or request at each end.
    event_id = event.get("node_id")
    if not isinstance(event_id, str) or not event_id:
        msg = "GitHub returned a connected event without a node ID"
        raise ValueError(msg)
    payload = api_graphql(_CONNECTED_EVENT, {"id": event_id}, token=token)
    connected = dig(payload, "data", "node")
    if payload.get("errors") or not isinstance(connected, dict):
        msg = "GitHub could not read the connected event"
        raise ValueError(msg)
    for endpoint in ("source", "subject"):
        row = connected.get(endpoint)
        if not isinstance(row, dict):
            msg = "GitHub returned a connected event without both endpoints"
            raise TypeError(msg)
        if not row:
            continue
        url, state = row.get("url"), row.get("state")
        if (
            not isinstance(url, str)
            or not url
            or not isinstance(state, str)
            or state not in {"OPEN", "CLOSED", "MERGED"}
        ):
            msg = "GitHub returned a connected pull request without a URL or state"
            raise ValueError(msg)
        yield {
            "html_url": url,
            "title": row.get("title"),
            "state": state.casefold(),
            "user": row.get("author"),
            "repository": {"full_name": dig(row, "repository", "nameWithOwner")},
            "pull_request": {"merged_at": row.get("mergedAt")},
        }


def _timeline_sources(path: str, *, token: str, include_connected: bool = False) -> Iterator[RawAPIDict]:
    for event in api_get_paginated(f"{path}/timeline?per_page=100", token=token, strict=True):
        if include_connected and event.get("event") == "connected":
            yield from _connected_pulls(event, token=token)
        elif event.get("event") == "cross-referenced" and isinstance(issue := dig(event, "source", "issue"), dict):
            yield issue


def _login(row: RawAPIDict) -> str:
    user = row.get("user")
    return str(user.get("login") or "") if isinstance(user, dict) else ""


def _repo(row: RawAPIDict) -> str:
    repository = row.get("repository")
    return str(repository.get("full_name") or "") if isinstance(repository, dict) else ""


def _closing_relation(url: str, issue_url: str, token: str) -> tuple[str, bool]:
    request = pr_ref_from_url(url)
    if request is None:
        msg = f"Unknown pull request URL {url}"
        raise ValueError(msg)
    fields = (
        "baseRefName baseRepository { defaultBranchRef { name } } "
        "closingIssuesReferences(first: 100, after: $after) { nodes { url } pageInfo { hasNextPage endCursor } }"
    )
    after: str | None = None
    seen: set[str] = set()
    while True:
        pull = pull_request(request.slug, request.pr_id, fields, token=token, after=after)
        branch = dig(pull, "baseRefName")
        default = dig(pull, "baseRepository", "defaultBranchRef", "name")
        links = dig(pull, "closingIssuesReferences")
        nodes = dig(links, "nodes")
        more = dig(links, "pageInfo", "hasNextPage")
        if not isinstance(branch, str) or not branch or not isinstance(default, str) or not default:
            break
        if (
            not isinstance(nodes, list)
            or not isinstance(more, bool)
            or not all(isinstance(row, dict) and isinstance(row.get("url"), str) for row in nodes)
        ):
            break
        closes = closes_issue_url(
            "",
            issue_url=issue_url,
            request=request,
            closing_urls=[row["url"] for row in nodes],
            on_default=branch == default,
        )
        if closes or not more or branch != default:
            return branch, closes
        cursor = dig(links, "pageInfo", "endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        after = cursor
    msg = f"Incomplete closing relations for {url}"
    raise ValueError(msg)


def related_pull_requests(issue_url: str, *, token: str) -> list[RawAPIDict]:
    """Every pull request that cross-references or is connected to the issue, once each."""
    found: dict[str, RawAPIDict] = {}
    for row in _timeline_sources(_issue_path(issue_url), token=token, include_connected=True):
        pull = row.get("pull_request")
        if not isinstance(pull, dict) or not (url := str(row.get("html_url") or "")):
            continue
        if url in found:
            continue
        branch, closes = _closing_relation(url, issue_url, token)
        merged_at = str(pull.get("merged_at") or "")
        found[url] = {
            "url": url,
            "title": str(row.get("title") or ""),
            "state": "merged" if merged_at else str(row.get("state") or ""),
            "author": _login(row),
            "merged_at": merged_at,
            "target_branch": branch,
            "repo": _repo(row),
            "closes": closes,
        }
    return list(found.values())


def linked_issues(issue_url: str, *, token: str) -> list[RawAPIDict]:
    """Directed dependencies and other issues that mention this one, with their current states."""
    path = _issue_path(issue_url)
    links: dict[tuple[str, str], RawAPIDict] = {}
    for direction, relation in (("blocked_by", "is_blocked_by"), ("blocking", "blocks")):
        endpoint = f"{path}/dependencies/{direction}?per_page=100"
        for row in api_get_paginated(endpoint, token=token, strict=True):
            url = row.get("html_url")
            if not isinstance(url, str) or not url or str(row.get("state")) not in {"open", "closed"}:
                msg = f"GitHub {endpoint} returned a dependency without an issue URL or state"
                raise ValueError(msg)
            links[url, relation] = _issue_link(row, url, relation)

    dependencies = {url for url, _ in links}
    for row in _timeline_sources(path, token=token):
        if "pull_request" not in row and (url := str(row.get("html_url") or "")) and url not in dependencies:
            links[url, "mentions"] = _issue_link(row, url, "mentions")
    return list(links.values())


def _issue_link(row: RawAPIDict, url: str, relation: str) -> RawAPIDict:
    return {"url": url, "title": str(row.get("title") or ""), "state": str(row.get("state") or ""), "link": relation}


def _commit_row(row: object) -> RawAPIDict:
    commit = row.get("commit") if isinstance(row, dict) else None
    commit = commit if isinstance(commit, dict) else {}
    committer = commit.get("committer")
    date = committer.get("date") if isinstance(committer, dict) else ""
    return {"title": str(commit.get("message") or "").split("\n", 1)[0], "date": str(date or "")}


def compare_branch(*, repo: str, branch: str, token: str) -> RawAPIDict:
    """The commits *branch* holds that the default branch lacks, with their titles and dates; read only."""
    if not (default := default_branch_of(repo, token=token)):
        msg = f"GitHub {repo} has no readable default branch"
        raise LookupError(msg)
    found: RawAPIDict = {"exists": True, "default_branch": default, "ahead": []}
    try:
        comparison = api_get(f"repos/{repo}/compare/{quote(default, safe='')}...{quote(branch, safe='')}", token=token)
    except CommandFailedError as exc:
        if is_not_found(exc):
            return {**found, "exists": False}
        raise
    commits = comparison.get("commits") if isinstance(comparison, dict) else None
    if not isinstance(commits, list):
        msg = f"GitHub {repo} returned an invalid branch comparison"
        raise TypeError(msg)
    return {**found, "ahead": [_commit_row(row) for row in commits]}
