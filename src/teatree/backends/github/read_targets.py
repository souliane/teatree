"""Which repositories a GitHub read targets, and whether the instance's declared rows let it read them."""

import re
from urllib.parse import parse_qs, unquote, urlparse

from teatree.config.repos_row import (
    DeclaredReposError,
    DeclaredRow,
    RemoteRepository,
    RepoAction,
    readable_declared_row,
)
from teatree.types import RawAPIDict
from teatree.utils.repo_argument import DOT_SEGMENT_REFUSAL, has_dot_segment
from teatree.utils.run import CommandFailedError

_REPO_PATH = re.compile(r"^/repos/([^/]+/[^/]+)(?:/|$)")
_SEARCH_REPO = re.compile(r'(?:^|\s)repo:(?:"([^"]+)"|([^\s"]+))', re.IGNORECASE)


def _targeted_reads(url: str) -> tuple[str, ...]:
    parsed = urlparse(url)
    if match := _REPO_PATH.match(unquote(parsed.path)):
        return (match[1],)
    if not parsed.path.startswith("/search/"):
        return ()
    return tuple(
        quoted or bare for query in parse_qs(parsed.query).get("q", []) for quoted, bare in _SEARCH_REPO.findall(query)
    )


def vet_read(url: str, *, project: str = "") -> DeclaredRow:
    """The row a GET of *url* is allowed on, judged on the path the request sends: one with a dot segment is refused."""
    if has_dot_segment(urlparse(url).path):
        raise CommandFailedError(["GET", url], 1, "", DOT_SEGMENT_REFUSAL)
    try:
        row = readable_declared_row()
    except DeclaredReposError as exc:
        raise CommandFailedError(["GET", url], 1, "", str(exc)) from exc
    for target in (project,) if project else _targeted_reads(url):
        if reason := RepoAction.READ.refusal(target, forge="github", row=row):
            raise CommandFailedError(["GET", url], 1, "", reason)
    return row


def search_project(item: RawAPIDict) -> str:
    for key in ("repository_url", "url", "html_url"):
        if not isinstance(url := item.get(key), str):
            continue
        if key == "html_url":
            if (target := RemoteRepository.from_item_url(url)) is not None and target.forge == "github":
                return target.project
        elif match := _REPO_PATH.match(unquote(urlparse(url).path)):
            return match[1]
    return ""
