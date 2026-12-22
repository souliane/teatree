"""Fresh open-issue listing and deterministic draft-relative candidate selection."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.modelkit.text_words import words_in
from teatree.types import RawAPIDict

ISSUE_CREATE_CANDIDATE_LIMIT = 20


class CandidateSummary(TypedDict):
    """The minimum an agent needs to judge one open candidate without a second read."""

    url: str
    title: str
    updated_at: str
    labels: object


@dataclass(frozen=True)
class OpenCandidates:
    all_open: dict[str, RawAPIDict]
    closest: dict[str, RawAPIDict]

    def closest_summaries(self) -> list[CandidateSummary]:
        return [
            CandidateSummary(
                url=url,
                title=str(issue.get("title") or ""),
                updated_at=str(issue.get("updated_at") or ""),
                labels=issue.get("labels") or [],
            )
            for url, issue in self.closest.items()
        ]


def description_of(issue: RawAPIDict) -> str:
    """GitLab uses description; GitHub uses body."""
    for key in ("description", "body"):
        value = issue.get(key)
        if isinstance(value, str):
            return value
    return ""


def issue_url_of(issue: RawAPIDict) -> str:
    """GitLab uses web_url; GitHub uses html_url."""
    for key in ("web_url", "html_url", "url"):
        value = issue.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def open_candidates(*, host: CodeHostBackend, repo: str) -> dict[str, RawAPIDict]:
    """Read fresh; ticket-scoped LandscapeArtifact may be stale."""
    return {url: issue for issue in host.list_repo_open_issues(repo=repo) if (url := issue_url_of(issue))}


def _overlap(first: set[str], second: set[str]) -> float:
    return len(first & second) / len(first | second) if first and second else 0.0


def _issue_number_key(url: str) -> tuple[int, int, str]:
    number = url.rsplit("/", 1)[-1]
    return (0, int(number), url) if number.isdecimal() else (1, 0, url)


def select_closest(
    live: Mapping[str, RawAPIDict],
    title: str,
    body: str,
    *,
    limit: int = ISSUE_CREATE_CANDIDATE_LIMIT,
) -> dict[str, RawAPIDict]:
    """Rank by similarity, then numeric issue number and URL."""
    title_words, body_words = words_in(title), words_in(body)

    def score(issue: RawAPIDict) -> float:
        raw_title = issue.get("title")
        issue_title = words_in(raw_title if isinstance(raw_title, str) else "")
        issue_body = words_in(description_of(issue))
        return (
            4 * _overlap(title_words, issue_title)
            + 2 * _overlap(title_words, issue_body)
            + 2 * _overlap(body_words, issue_title)
            + _overlap(body_words, issue_body)
        )

    urls = sorted(live, key=lambda url: (-score(live[url]), _issue_number_key(url)))[:limit]
    return {url: live[url] for url in urls}


def closest_open_candidates(*, host: CodeHostBackend, repo: str, title: str, body: str) -> OpenCandidates:
    all_open = open_candidates(host=host, repo=repo)
    return OpenCandidates(all_open=all_open, closest=select_closest(all_open, title, body))
