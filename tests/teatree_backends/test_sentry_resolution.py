import json
from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.backends.sentry import SentryClient
from teatree.config.closed_projects import ProjectWriteRefusedError
from tests._declared_repos import declaring, entry
from tests._github_api_fake import TOKEN, FakeGitHub

ISSUE = "/api/0/organizations/example/issues/42/"
REPO = "example/repo"
URL = f"https://github.com/{REPO}/pull/3"
STAMP = "2026-01-05T00:00:00Z"


@pytest.mark.parametrize(
    "case",
    [
        "merged",
        "open",
        "link open",
        "link closed",
        "no fixes",
        "no regression evidence",
        "missing",
        "no timestamp",
        "regressed",
        "unmapped",
        "no link",
        "wrong host",
        "closed",
        "unreadable",
        "issue alias",
    ],
)
def test_resolution_checks_the_issue_link_and_its_live_forge_state(case: str) -> None:
    requests: list[tuple[str, str]] = []
    link = {
        "id": "3",
        "repository": {"name": REPO if case != "unmapped" else ""},
        "externalUrl": URL,
        "status": {"link open": "open", "link closed": "closed"}.get(case, "merged"),
        "mergedAt": STAMP,
    }
    if case == "no link":
        del link["externalUrl"]
    evidence = {"latestRegressionAt": STAMP if case == "regressed" else None, "pullRequests": [link]}
    if case == "no fixes":
        evidence["pullRequests"] = []
    if case == "no regression evidence":
        del evidence["latestRegressionAt"]
    fake = FakeGitHub()
    fake.answer(
        "GET",
        f"/repos/{REPO}/pulls/3",
        {
            "title": "Fix",
            "html_url": URL if case != "wrong host" else URL.replace("github.com", "other.invalid"),
            "merged": case != "open",
            "merged_at": "" if case == "no timestamp" else STAMP,
        },
        status=404 if case == "missing" else 200,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        issue_id = "43" if case == "issue alias" else "42"
        if (request.method, request.url.path) == ("GET", ISSUE):
            return httpx.Response(200, json={"id": issue_id, "status": "unresolved"})
        if request.method == "GET":
            return httpx.Response(200, json=evidence)
        assert json.loads(request.content) == {"status": "resolved"}
        return httpx.Response(200, json={"id": issue_id, "status": "resolved"})

    client = SentryClient(org="example", token="example")
    http = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(respond))
    with (
        patch.object(client, "_client", return_value=http),
        patch("teatree.core.forge_host_factory.code_host_for_url", return_value=GitHubCodeHost(token=TOKEN)),
        declaring([entry("repo", REPO, closed=case == "closed")], readable=case != "unreadable"),
        fake.serving(),
    ):
        if case == "merged":
            assert client.resolve_issue("42")["status"] == "resolved"
            assert fake.targets
        else:
            with pytest.raises((ValueError, ProjectWriteRefusedError)):
                client.resolve_issue("42")
    expected = [("GET", ISSUE), ("GET", f"{ISSUE}pull-requests/")]
    if case == "issue alias":
        assert requests == [("GET", ISSUE)]
        assert not fake.targets
    else:
        assert requests == ([*expected, ("PUT", ISSUE)] if case == "merged" else expected)


@pytest.mark.parametrize("case", ["merged", "open", "wrong project", "wrong host", "closed"])
def test_resolution_accepts_gitlabs_sentry_repository_display_name_and_link(case: str) -> None:
    project = "example/group/fix-service"
    base = "https://forge.example.com"
    pr_path = f"{project}/-/merge_requests/3"
    live_url = {
        "wrong host": f"https://other.example.com/{pr_path}",
        "wrong project": f"{base}/example/other/-/merge_requests/3",
    }.get(case, f"{base}/{pr_path}")
    link = {
        "id": "3",
        "repository": {
            "id": "17",
            "name": "Example / Group / Fix Service",
            "url": f"{base}/{project}",
            "provider": {"id": "integrations:gitlab", "name": "Gitlab"},
        },
        "externalUrl": f"{base}/{project}/merge_requests/3",
        "status": "merged",
    }
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.host == "forge.example.com":
            endpoint = f"/api/v4/projects/{quote(project, safe='')}/merge_requests/3"
            assert request.method == "GET"
            assert request.url.raw_path == endpoint.encode()
            return httpx.Response(
                200,
                json={
                    "title": "Fix",
                    "web_url": live_url,
                    "state": "opened" if case == "open" else "merged",
                    "merged_at": STAMP,
                },
            )
        if request.url.path.endswith("/pull-requests/"):
            return httpx.Response(200, json={"latestRegressionAt": None, "pullRequests": [link]})
        return httpx.Response(200, json={"id": "42", "status": "resolved"})

    sentry = SentryClient(org="example", token="example")
    host = GitLabCodeHost(token="example", base_url=f"{base}/api/v4")
    http = httpx.Client(base_url=sentry.base_url, transport=httpx.MockTransport(respond))
    with (
        patch.object(sentry, "_client", return_value=http),
        patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond),
        patch("teatree.core.forge_host_factory.code_host_for_url", return_value=host),
        declaring([entry("repo", project, closed=case == "closed")]),
    ):
        if case == "merged":
            assert sentry.resolve_issue("42")["status"] == "resolved"
        else:
            with pytest.raises((ValueError, ProjectWriteRefusedError)):
                sentry.resolve_issue("42")
    assert calls[:2] == [("GET", ISSUE), ("GET", f"{ISSUE}pull-requests/")]
    assert calls[2][0] == "GET"
    assert calls[2][1].endswith("/merge_requests/3")
    assert [call for call in calls if call[0] == "PUT"] == ([("PUT", ISSUE)] if case == "merged" else [])
