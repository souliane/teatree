"""The resolved repository decides whether a forge write can leave the backend."""

from unittest.mock import patch

import httpx
import pytest

from teatree.backends.github import GitHubCodeHost, pr_create
from teatree.backends.github.api import api_write
from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.config.closed_projects import ProjectWriteRefusedError
from teatree.config.repos_row import RowRead
from teatree.core.backend_protocols import PullRequestSpec
from tests._declared_repos import declaring, entry, pin_row, row_of
from tests._forge_write_kit import FakeGitLab
from tests._github_api_fake import TOKEN, FakeGitHub

pytestmark = pytest.mark.usefixtures("on_the_built_in_overlay")

SLUG = "example-owner/example-repo"
OLD_SLUG = "example-owner/old-repo"


@pytest.mark.parametrize("lookup_status", [200, 404])
def test_github_creation_confirms_the_repository_even_with_an_explicit_base(
    lookup_status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{OLD_SLUG}", {"full_name": SLUG}, status=lookup_status)
    monkeypatch.setattr(pr_create.git, "remote_slug", lambda **_kwargs: OLD_SLUG)
    spec = PullRequestSpec(".", "topic", "Title", "Description", target_branch="main")
    with (
        declaring([entry("repo", SLUG, closed=True)]),
        fake.serving(),
        pytest.raises(ProjectWriteRefusedError),
    ):
        pr_create.create_pr(spec, token=TOKEN)
    assert fake.targets == [f"GET /repos/{OLD_SLUG}"]


class _MovedGitLab(FakeGitLab):
    status = 200

    def _transport(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/projects/21":
            self.requests.append(request)
            return httpx.Response(self.status, json={"id": 21, "path_with_namespace": SLUG}, request=request)
        return super()._transport(request)


@pytest.mark.parametrize("lookup_status", [200, 404])
def test_gitlab_creation_checks_the_live_path_of_a_cached_project(lookup_status: int) -> None:
    gitlab = _MovedGitLab()
    gitlab.status = lookup_status
    with (
        gitlab,
        declaring([entry("repo", SLUG, closed=True)]),
        patch("teatree.backends.gitlab.http_client.forge_write_hook", return_value=None),
        patch.object(gitlab, "_answer", return_value={"id": 21, "path_with_namespace": OLD_SLUG, "path": "old-repo"}),
    ):
        client = GitLabAPI(token="example")
        assert client.resolve_project(OLD_SLUG) is not None
        with pytest.raises(ProjectWriteRefusedError):
            GitLabCodeHost(client=client).create_pr(PullRequestSpec(OLD_SLUG, "topic", "Title", "Description"))
    assert gitlab.writes == []
    assert gitlab.requests[-1].url.path == "/api/v4/projects/21"


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, row_of(entry("repo", SLUG, closed=True, closed_exempt_issues=[7])))


@pytest.mark.usefixtures("closed")
def test_gitlab_creation_checks_the_resolved_project() -> None:
    client = GitLabAPI(token="example")
    project = ProjectInfo(21, SLUG.upper(), "repo")
    with (
        patch.object(client, "resolve_project", return_value=project),
        patch.object(client, "get_json", return_value={"path_with_namespace": SLUG}),
        patch.object(client, "post_json") as post,
        pytest.raises(ProjectWriteRefusedError),
    ):
        GitLabCodeHost(client=client).create_pr(PullRequestSpec("old-group/repo", "topic", "Title", "Description"))
    post.assert_not_called()


@pytest.mark.usefixtures("closed")
@pytest.mark.parametrize(
    ("method", "resource"),
    [("POST", "pulls"), ("PATCH", "pulls/7"), ("POST", "issues"), ("POST", "issues/8/comments"), ("POST", "hooks")],
)
def test_closed_github_resources_withhold_the_request(method: str, resource: str) -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}", {"full_name": SLUG})
    with fake.serving(), pytest.raises(ProjectWriteRefusedError):
        api_write(f"repos/{SLUG}/{resource}", {}, method=method, token=TOKEN)
    assert fake.targets == [f"GET /repos/{SLUG}"]


@pytest.mark.usefixtures("closed")
def test_an_exempt_issue_number_does_not_open_a_pull_request() -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}", {"full_name": SLUG})
    fake.answer("GET", f"/repos/{SLUG}/issues/7", {"number": 7, "pull_request": {}})
    with fake.serving(), pytest.raises(ProjectWriteRefusedError):
        api_write(f"repos/{SLUG}/issues/7/labels", {}, method="POST", token=TOKEN)
    assert fake.targets == [f"GET /repos/{SLUG}", f"GET /repos/{SLUG}/issues/7"]


@pytest.mark.usefixtures("closed")
def test_the_review_thread_repository_comes_from_github() -> None:
    queries: list[str] = []

    def answer(query: str, _variables: dict[str, object]) -> object:
        queries.append(query)
        return {"data": {"node": {"pullRequest": {"repository": {"nameWithOwner": SLUG}}}}}

    fake = FakeGitHub(graphql=answer)
    with fake.serving(), pytest.raises(ProjectWriteRefusedError):
        GitHubCodeHost(token=TOKEN).resolve_review_thread(repo="example/elsewhere", pr_iid=7, thread_id="T1")
    assert len(queries) == 1
    assert "mutation" not in queries[0]


def test_unreadable_project_settings_withhold_even_an_otherwise_open_write(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_row(monkeypatch, None, readable=False)
    fake = FakeGitHub()
    fake.answer("GET", "/repos/example/other", {"full_name": "example/other"})
    with fake.serving(), pytest.raises(ProjectWriteRefusedError):
        api_write("repos/example/other/pulls", {}, method="POST", token=TOKEN)
    assert fake.targets == ["GET /repos/example/other"]


def test_a_failed_first_read_ends_the_write_attempt() -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}", {"full_name": SLUG})
    with (
        patch(
            "teatree.config.repos_row.read_row",
            side_effect=[RowRead(None, readable=False), RowRead(None, readable=True)],
        ) as read,
        fake.serving(),
        pytest.raises(ProjectWriteRefusedError),
    ):
        api_write(f"repos/{SLUG}/pulls", {}, method="POST", token=TOKEN)
    read.assert_called_once()
    assert fake.targets == [f"GET /repos/{SLUG}"]


def test_a_thread_lookup_applies_only_to_the_graphql_endpoint() -> None:
    fake = FakeGitHub(
        graphql=lambda _q, _v: {"data": {"node": {"pullRequest": {"repository": {"nameWithOwner": "example/open"}}}}}
    )
    query = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { id } } }"
    with (
        fake.serving(),
        patch("teatree.backends.github.api.forge_write_hook") as hook,
        pytest.raises(ProjectWriteRefusedError),
    ):
        api_write(f"repos/{SLUG}/pulls", {"query": query, "variables": {"id": "T1"}}, method="GRAPHQL", token=TOKEN)
    hook.return_value.write.assert_not_called()
    assert not fake.requests
