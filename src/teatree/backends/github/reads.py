"""GitHub's read interface: the PR, review, comment and issue reads, and no write.

tach ``[[interfaces]]`` limits direct name imports to the ``tach.toml`` expose list;
``tests/conformance/test_forge_read_interface.py`` fences module bindings.
Writes stay on :class:`teatree.backends.github.client.GitHubCodeHost`.
"""

from typing import cast
from urllib.parse import quote_plus

from teatree.backends.errors import IssueNotFoundError
from teatree.backends.github.api import api_get, api_get_paginated, api_search
from teatree.backends.github.call_failure import is_not_found
from teatree.backends.github.issue_refs import parse_issue_ref
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

__all__ = [
    "get_issue",
    "list_issue_comments",
    "list_pr_comments",
    "list_pr_commits",
    "list_pr_reviews",
    "list_prs",
    "list_repo_open_issues",
]


def list_prs(*, repo: str, state: str = "", author: str = "", token: str) -> list[RawAPIDict]:
    """PRs on ``owner/repo`` by search, so *author* is a qualifier the ``pulls`` list cannot take; empty means any."""
    terms = [f"repo:{repo} is:pr", *([f"is:{state}"] if state else []), *([f"author:{author}"] if author else [])]
    return api_search(f"search/issues?q={quote_plus(' '.join(terms))}&per_page=100", token=token)


def _list_or_empty_when_gone(endpoint: str, *, token: str) -> list[RawAPIDict]:
    """``[]`` only for a genuine 404; any other failure re-raises rather than reading as an empty list."""
    try:
        return api_get_paginated(endpoint, token=token)
    except CommandFailedError as exc:
        if is_not_found(exc):
            return []
        raise


def list_pr_commits(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict]:
    return _list_or_empty_when_gone(f"repos/{repo}/pulls/{pr_iid}/commits?per_page=100", token=token)


def list_pr_reviews(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict]:
    """Submitted reviews; a ``PENDING`` one is visible only to the account that owns it, as a GitLab draft note."""
    return _list_or_empty_when_gone(f"repos/{repo}/pulls/{pr_iid}/reviews?per_page=100", token=token)


def list_pr_comments(*, repo: str, pr_iid: int, token: str) -> list[RawAPIDict]:
    """Every comment or an error: a page that is no list of comments raises, so the list is never read short."""
    return api_get_paginated(f"repos/{repo}/issues/{pr_iid}/comments?per_page=100", token=token, strict=True)


def list_issue_comments(*, issue_url: str, token: str) -> list[RawAPIDict]:
    ref = parse_issue_ref(issue_url)
    if ref is None:
        return []
    repo, number = ref
    return api_get_paginated(f"repos/{repo}/issues/{number}/comments?per_page=100", token=token)


def get_issue(*, issue_url: str, token: str) -> RawAPIDict:
    """The issue at *issue_url*; :class:`IssueNotFoundError` only for a 404, any other failure propagates."""
    ref = parse_issue_ref(issue_url)
    if ref is None:
        return {"error": f"Not a GitHub issue URL: {issue_url}"}
    repo, number = ref
    try:
        data = api_get(f"repos/{repo}/issues/{number}", token=token)
    except CommandFailedError as exc:
        if is_not_found(exc):
            raise IssueNotFoundError(issue_url) from exc
        raise
    return cast("RawAPIDict", data) if isinstance(data, dict) else {"error": f"Issue not found: {issue_url}"}


def list_repo_open_issues(*, repo: str, token: str) -> list[RawAPIDict]:
    """Every open issue, from the issues list, not search, whose index lags a just-filed issue; PRs are dropped."""
    raw = api_get_paginated(f"repos/{repo}/issues?state=open&per_page=100", token=token)
    return [issue for issue in raw if "pull_request" not in issue]
