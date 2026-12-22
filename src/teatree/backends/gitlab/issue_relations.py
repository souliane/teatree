"""What else on the forge names one issue (merge requests, linked issues), and what a ticket's branch holds.

GitLab lists a merge request that mentions the issue from any project and by any author, so a colleague's
request in another repository is found. A link that does not resolve to an issue raises, never reads as none.
"""

from urllib.parse import quote, quote_plus

import httpx

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.issue_notes import _resolve_issue
from teatree.types import RawAPIDict
from teatree.utils.close_keywords import closes_issue_url
from teatree.utils.url_slug import pr_ref_from_url


def _issue_path(client: GitLabAPI, issue_url: str) -> str:
    resolved = _resolve_issue(client, issue_url)
    if isinstance(resolved, tuple):
        project_id, iid = resolved
        return f"projects/{project_id}/issues/{iid}"
    raise LookupError(resolved)


def _author(row: RawAPIDict) -> str:
    author = row.get("author")
    return str(author.get("username") or "") if isinstance(author, dict) else ""


def _merge_request(row: RawAPIDict, *, closes: bool) -> RawAPIDict:
    references = row.get("references")
    full = str(references.get("full") or "") if isinstance(references, dict) else ""
    return {
        "url": str(row.get("web_url") or ""),
        "title": str(row.get("title") or ""),
        "state": str(row.get("state") or ""),
        "author": _author(row),
        "merged_at": str(row.get("merged_at") or ""),
        "target_branch": str(row.get("target_branch") or ""),
        "repo": full.split("!", 1)[0],
        "closes": closes,
    }


def related_merge_requests(client: GitLabAPI, issue_url: str) -> list[RawAPIDict]:
    """Every merge request that mentions the issue or closes it on merge, once each; ``closes`` says which close it."""
    path = _issue_path(client, issue_url)
    rows = [
        *(
            (row, False)
            for row in client.get_json_paginated(f"{path}/related_merge_requests?per_page=100", require_list=True)
        ),
        *((row, True) for row in client.get_json_paginated(f"{path}/closed_by?per_page=100", require_list=True)),
    ]
    found = {request["url"]: request for row, closes in rows if (request := _merge_request(row, closes=closes))["url"]}
    for request in found.values():
        if request["closes"]:
            ref = pr_ref_from_url(str(request["url"]))
            project = client.resolve_project(ref.slug) if ref else None
            if ref is None or project is None or not project.default_branch or not request["target_branch"]:
                msg = f"Missing target branch identity for {request['url']}"
                raise ValueError(msg)
            request["closes"] = closes_issue_url(
                "",
                issue_url=issue_url,
                request=ref,
                closing_urls=[issue_url],
                on_default=request["target_branch"] == project.default_branch,
            )
    return list(found.values())


def linked_issues(client: GitLabAPI, issue_url: str) -> list[RawAPIDict]:
    """The issues linked to the issue, each with how it is linked: relates, blocks or is blocked by."""
    return [
        {
            "url": str(row.get("web_url") or ""),
            "title": str(row.get("title") or ""),
            "state": str(row.get("state") or ""),
            "link": str(row.get("link_type") or ""),
        }
        for row in client.get_json_paginated(f"{_issue_path(client, issue_url)}/links")
    ]


def _branch_exists(client: GitLabAPI, project_id: int, branch: str) -> bool:
    try:
        row = client.get_json(f"projects/{project_id}/repository/branches/{quote(branch, safe='')}")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            return False
        raise
    if not isinstance(row, dict) or row.get("name") != branch:
        msg = f"GitLab returned an invalid branch identity for {branch!r}"
        raise TypeError(msg)
    return True


def compare_branch(client: GitLabAPI, *, repo: str, branch: str) -> RawAPIDict:
    """Compare against the default branch. A missing comparison alone cannot establish branch absence."""
    project = client.resolve_project(repo)
    if project is None:
        msg = f"Could not resolve project: {repo}"
        raise LookupError(msg)
    found: RawAPIDict = {"exists": True, "default_branch": project.default_branch, "ahead": []}
    endpoint = (
        f"projects/{project.project_id}/repository/compare"
        f"?from={quote_plus(project.default_branch)}&to={quote_plus(branch)}"
    )
    try:
        comparison = client.get_json(endpoint)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != httpx.codes.NOT_FOUND or branch == project.default_branch:
            raise
        if _branch_exists(client, project.project_id, branch) or not _branch_exists(
            client, project.project_id, project.default_branch
        ):
            raise
        return {**found, "exists": False}
    commits = comparison.get("commits") if isinstance(comparison, dict) else None
    if not isinstance(commits, list):
        msg = f"GitLab {repo} returned an invalid branch comparison"
        raise TypeError(msg)
    ahead = []
    for commit in commits:
        if not isinstance(commit, dict) or not isinstance(title := commit.get("title"), str):
            msg = f"GitLab {repo} returned an invalid branch comparison commit"
            raise TypeError(msg)
        date = commit.get("committed_date") or commit.get("created_at") or ""
        if not isinstance(date, str):
            msg = f"GitLab {repo} returned an invalid branch comparison date"
            raise TypeError(msg)
        ahead.append({"title": title, "date": date})
    return {**found, "ahead": ahead}
