"""Sentry error tracking backend."""

import re
from datetime import datetime
from typing import cast

import httpx

from teatree.backends.http_retry import SimpleRetryTransport
from teatree.config.closed_projects import refuse_write
from teatree.core import forge_host_factory
from teatree.core.pr_message import confirms_pr_url
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import ProjectLocation, pr_ref_from_url


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


def _fix_repository(evidence: object) -> str:
    if not isinstance(evidence, dict) or "latestRegressionAt" not in evidence:
        return ""
    regression = evidence["latestRegressionAt"]
    since = _timestamp(regression)
    links = evidence.get("pullRequests")
    if (regression is not None and since is None) or not isinstance(links, list):
        return ""
    return _linked_repository(links, since)


def _linked_pull_request(link: object) -> tuple[PrRef, ProjectLocation, str] | None:
    match link:
        case {"externalUrl": str(url), "repository": {"name": str(name)} as repository, "id": str(number)}:
            ref = pr_ref_from_url(url)
        case _:
            return None
    if not ref or not ref.host or number != str(ref.pr_id):
        return None
    location = ProjectLocation.of(url)._replace(path=ref.slug)
    if location.scheme not in {"https", "http"}:
        return None
    if ref.host_kind == "gitlab":
        if repository.get("url") != location.url:
            return None
        url = f"{location.url}/-/merge_requests/{ref.pr_id}"
    elif name != ref.slug:
        return None
    return ref, location, url


def _linked_repository(links: list[object], since: datetime | None) -> str:
    projects: set[ProjectLocation] = set()
    merged = False
    for link in links:
        if not isinstance(link, dict) or (pull := _linked_pull_request(link)) is None:
            return ""
        ref, location, url = pull
        projects.add(location)
        if len(projects) > 1:
            return ""
        if link.get("status") != "merged":
            continue
        host = forge_host_factory.code_host_for_url(url)
        if host is None or not confirms_pr_url(host, ref, url):
            return ""
        state = host.fetch_pr_merge_state(slug=ref.slug, pr_id=ref.pr_id)
        landed = _timestamp(state.merged_at)
        if not state.is_merged or landed is None:
            return ""
        merged |= since is None or landed > since
    return projects.pop().path if merged else ""


class SentryClient:
    """Sentry API client — fetches issue summaries for retro/triage skills.

    Every read runs under the shared bounded-retry transport
    (:class:`~teatree.backends.http_retry.SimpleRetryTransport`) so a transient
    ``5xx`` / ``429`` / connect timeout is retried instead of breaking the caller;
    reads are idempotent GETs. Knobs default from ``T3_SENTRY_HTTP_*``.
    """

    def __init__(self, *, token: str, org: str, base_url: str = "https://sentry.io") -> None:
        self.token = token
        self.org = org
        self.base_url = base_url.rstrip("/")
        self._transport = SimpleRetryTransport(env_prefix="T3_SENTRY_HTTP")

    def get_top_issues(self, *, project: str, limit: int = 10) -> list[dict[str, object]]:
        with self._client() as client:
            response = self._transport.run(
                lambda: client.get(
                    f"/api/0/projects/{self.org}/{project}/issues/",
                    params={"query": "is:unresolved", "sort": "freq", "limit": limit},
                ),
                idempotent=True,
            )
            response.raise_for_status()
            return cast("list[dict[str, object]]", response.json())

    def get_issue(self, issue_id: str) -> dict[str, object]:
        with self._client() as client:
            response = self._transport.run(lambda: client.get(f"/api/0/issues/{issue_id}/"), idempotent=True)
            response.raise_for_status()
            return cast("dict[str, object]", response.json())

    def resolve_issue(self, issue_id: str) -> RawAPIDict:
        """Resolve the issue only when its resolving pull requests include a merged fix for this occurrence."""
        if not re.fullmatch(r"[1-9][0-9]*", issue_id):
            msg = "Resolution requires a numeric Sentry issue ID"
            raise ValueError(msg)
        path = f"/api/0/organizations/{self.org}/issues/{issue_id}/"
        with self._client() as client:
            current = self._transport.run(lambda: client.get(path), idempotent=True)
            current.raise_for_status()
            issue = current.json()
            if not isinstance(issue, dict) or issue.get("id") != issue_id:
                msg = f"Sentry did not confirm the requested issue {issue_id}"
                raise ValueError(msg)
            evidence = self._transport.run(lambda: client.get(f"{path}pull-requests/"), idempotent=True)
            evidence.raise_for_status()
            if not (project := _fix_repository(evidence.json())):
                msg = f"Sentry issue {issue_id} has no confirmed merged fix for this occurrence"
                raise ValueError(msg)
            refuse_write(project)
            response = client.put(path, json={"status": "resolved"})
            response.raise_for_status()
            issue = response.json()
        if not isinstance(issue, dict) or issue.get("id") != issue_id or issue.get("status") != "resolved":
            msg = f"Sentry did not confirm resolution of issue {issue_id}"
            raise ValueError(msg)
        return issue

    def get_issue_events(self, issue_id: str, *, limit: int = 10) -> list[dict[str, object]]:
        with self._client() as client:
            response = self._transport.run(
                lambda: client.get(f"/api/0/issues/{issue_id}/events/", params={"limit": limit}),
                idempotent=True,
            )
            response.raise_for_status()
            return cast("list[dict[str, object]]", response.json())

    def list_projects(self) -> list[dict[str, object]]:
        with self._client() as client:
            response = self._transport.run(
                lambda: client.get(f"/api/0/organizations/{self.org}/projects/"), idempotent=True
            )
            response.raise_for_status()
            return cast("list[dict[str, object]]", response.json())

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=15.0,
        )
