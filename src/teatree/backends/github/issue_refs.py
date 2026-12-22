"""The repository and number a GitHub issue URL or API path names."""

import re
from urllib.parse import urlparse, urlsplit

from teatree.utils.forge import GITHUB_API_URL
from teatree.utils.forge_repository import canonical_github_repository

_ISSUE_URL_RE = re.compile(r"^/(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>\d+)/?$")


def comment_issue_number(url: object, project: str) -> int | None:
    if not isinstance(url, str):
        return None
    try:
        issue = urlsplit(url)
    except ValueError:
        return None
    api = urlsplit(GITHUB_API_URL)
    if (
        (issue.scheme, issue.netloc) != (api.scheme, api.netloc)
        or issue.query
        or issue.fragment
        or not issue.path.startswith("/repos/")
    ):
        return None
    ref = _issue_ref(issue.path.removeprefix("/repos"))
    if ref is None or canonical_github_repository(ref[0]) != canonical_github_repository(project):
        return None
    return ref[1]


def _issue_ref(path: str) -> tuple[str, int] | None:
    match = _ISSUE_URL_RE.match(path)
    return None if match is None else (f"{match['owner']}/{match['repo']}", int(match["number"]))


def parse_issue_ref(issue_url: str) -> tuple[str, int] | None:
    """The ``(owner/repo, number)`` of a GitHub issue URL, or ``None`` when unparsable."""
    return _issue_ref(urlparse(issue_url).path)
