# test-path: cross-cutting — the issue listings of intake, the assigned-issue sync and the MCP tool share one forge.
"""GitLab.com refuses a global scope=all search: a listing asks each project, or the token's own assigned issues."""

import logging
import os
import re
import tempfile
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import override
from unittest.mock import patch
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.sync import GitLabSyncBackend
from teatree.backends.gitlab.sync_issues import fetch_assigned_issues
from teatree.backends.types import Service
from teatree.config.settings import TeaTreeConfig
from teatree.core.intake.factory_admission import assignee_handles
from teatree.core.intake.landscape_gather import LandscapeForgeReadError, LandscapeReport, run_landscape
from teatree.core.intake.landscape_persist import persist_intake_landscape
from teatree.core.models import KnownIssue, LandscapeArtifact, Task, Ticket, Worktree
from teatree.core.overlay import OverlayBase, OverlayConfig, ProvisionStep
from teatree.core.overlay_loader import get_overlay, reset_overlay_cache
from teatree.core.overlay_repos import issue_project_slugs, owned_repo_slugs
from teatree.core.overlays.metadata import MetadataHooks
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.dispatch import dispatch
from teatree.loop.persistence import persist_agent_actions
from teatree.mcp.server import build_server
from teatree.mcp.service_resolver import FORGE_CLIENTS, ServiceClient
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict, SyncResult
from tests._declared_repos import declaring, entry
from tests._followup_forge_kit import SCENE_REPO_SPECS
from tests._forge_write_kit import TOKEN, FakeGitLab
from tests._intake_kit import BILLINGAPI, BILLINGAPI_ISSUE, colleague_issue, factory_scanner, scan
from tests._overlay_hooks import bind_hooks

pytestmark = pytest.mark.usefixtures("factory_scene")

BOT = "factory-bot"
FACTORY = "example-group/tooling/example-factory"
FACTORY_ISSUE = f"https://gitlab.com/{FACTORY}/-/work_items/681"
FACTORY_ISSUES_URL = f"https://gitlab.com/api/v4/projects/{FACTORY.replace('/', '%2F')}/issues"
TRACKER = "example-group/tracker"
TRACKER_ISSUE = f"https://gitlab.com/{TRACKER}/-/issues/8"
SCOPE_REFUSAL = (
    "400 Bad request - scope=all is not supported on this endpoint. "
    "Use created_by_me or assigned_to_me, or query a specific group or project."
)
PROJECT_ISSUES = re.compile(r"projects/(?P<project>.+)/issues")
SCOPE_ISSUE_ROUTES = {f"projects/{spec.project_path}/issues" for spec in SCENE_REPO_SPECS}
ALPHA_API = "https://gitlab.com/api/v4"
ALPHA, ALPHA_ISSUE = "acme/alpha-app", "https://gitlab.com/acme/alpha-app/-/issues/1"
BETA_API, BETA_TOKEN = "https://gitlab.beta.test/api/v4", "beta-overlay-account-token"
BETA, BETA_ISSUE = "acme/beta-app", "https://gitlab.beta.test/acme/beta-app/-/issues/2"
NOBODYS_TOKEN = "a-token-no-project-accepts"

type Listing = Callable[[GitLabCodeHost, tuple[str, ...]], list[RawAPIDict]]

LISTINGS: dict[str, Listing] = {
    "assigned": lambda host, slugs: host.list_assigned_issues(assignee=BOT, repo_slugs=slugs),
    "authored": lambda host, slugs: host.list_authored_issues(author=BOT, repo_slugs=slugs),
    "labeled": lambda host, slugs: host.list_labeled_issues(label="backend", repo_slugs=slugs),
}


def route(request: httpx.Request) -> str:
    return unquote(request.url.raw_path.decode().split("?", 1)[0].removeprefix("/api/v4/"))


class GitLabWithoutGlobalIssueSearch(FakeGitLab):
    """GitLab.com as of 6 Nov 2026: the global issues listing refuses scope=all; a project's own listing answers."""

    def __init__(self, issues: dict[str, list[RawAPIDict]] | None = None) -> None:
        super().__init__(login=BOT)
        self.issues = issues or {}
        self.failing_project = ""
        self.failing_status = 404
        self.token_reading_project: dict[str, str] = {}

    @property
    def issue_routes(self) -> list[str]:
        return [route(request) for request in self.requests if route(request).endswith("issues")]

    @property
    def board_routes(self) -> list[str]:
        return [
            route(request) for request in self.requests if request.url.params.get("order_by") == "relative_position"
        ]

    @property
    def assignment_routes(self) -> list[str]:
        return [route(request) for request in self.requests if request.url.params.get("assignee_username")]

    def _transport(self, request: httpx.Request) -> httpx.Response:
        listing = PROJECT_ISSUES.fullmatch(route(request))
        if route(request) == "issues" and "all" in parse_qs(request.url.query.decode()).get("scope", []):
            self.requests.append(request)
            return httpx.Response(400, json={"message": SCOPE_REFUSAL}, request=request)
        if listing and self._refuses(listing["project"], request.headers["private-token"]):
            self.requests.append(request)
            return httpx.Response(self.failing_status, json={"message": "refused"}, request=request)
        if listing:
            self.requests.append(request)
            issues = self.issues.get(listing["project"], [])
            if assignee := request.url.params.get("assignee_username"):
                issues = [issue for issue in issues if assignee in assignee_handles(issue)]
            if request.url.params.get("assignee_id") == "Any":
                issues = [issue for issue in issues if assignee_handles(issue)]
            return httpx.Response(200, json=issues, headers={"x-next-page": ""}, request=request)
        return super()._transport(request)

    def _assigned_to_me(self, issue: RawAPIDict) -> bool:
        assignees = issue.get("assignees")
        return isinstance(assignees, list) and any(
            isinstance(person, dict) and person.get("username") == self.login for person in assignees
        )

    def _refuses(self, project: str, token: str) -> bool:
        return project == self.failing_project or self.token_reading_project.get(project, token) != token

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> object:
        if method == "GET" and (detail := re.fullmatch(r"projects/[0-9]+/issues/([0-9]+)", route)):
            return next(
                (
                    issue
                    for issues in self.issues.values()
                    for issue in issues
                    if str(issue["web_url"]).endswith(f"/{detail[1]}")
                ),
                {},
            )
        if method == "GET" and route == "issues":
            return [issue for listed in self.issues.values() for issue in listed if self._assigned_to_me(issue)]
        if method == "GET" and route.endswith(("merge_requests", "closed_by")):
            return []
        return super()._answer(method, route, payload)


def _host(token: str = TOKEN, *, api: str = ALPHA_API) -> GitLabCodeHost:
    return GitLabCodeHost(client=GitLabAPI(token=token, base_url=api))


def _issue(url: str, *, title: str = "an issue") -> RawAPIDict:
    return {
        "web_url": url,
        "title": title,
        "state": "opened",
        "labels": ["backend"],
        "author": {"username": BOT},
        "assignees": [{"username": BOT}],
    }


@pytest.mark.parametrize("listing", LISTINGS)
def test_each_listing_asks_every_scope_project_alone_and_never_the_global_endpoint(listing: str) -> None:
    scope = tuple(spec.project_path for spec in SCENE_REPO_SPECS)
    held = {slug: [_issue(f"https://gitlab.com/{slug}/-/issues/1")] for slug in (scope[0], scope[-1])}

    with GitLabWithoutGlobalIssueSearch(issues=held) as gitlab:
        found = LISTINGS[listing](_host(), scope)

    assert len(scope) > 1
    assert gitlab.issue_routes == [f"projects/{slug}/issues" for slug in scope]
    assert not any("scope" in request.url.params for request in gitlab.requests)
    assert [issue["web_url"] for issue in found] == [f"https://gitlab.com/{slug}/-/issues/1" for slug in held]


@pytest.mark.parametrize("listing", LISTINGS)
def test_an_empty_scope_is_an_error_and_sends_nothing(listing: str) -> None:
    with GitLabWithoutGlobalIssueSearch() as gitlab, pytest.raises(ValueError, match="repository scope"):
        LISTINGS[listing](_host(), ())

    assert gitlab.issue_routes == []


def test_the_global_merge_request_listings_keep_the_scope_gitlab_still_accepts() -> None:
    with GitLabWithoutGlobalIssueSearch() as gitlab:
        host = _host()
        host.list_my_prs(author=BOT)
        host.list_review_requested_prs(reviewer=BOT)
        host.list_my_merged_prs(author=BOT)

    merge_request_queries = [request.url.params for request in gitlab.requests if route(request) == "merge_requests"]
    assert len(merge_request_queries) == 3
    assert all(query["scope"] == "all" for query in merge_request_queries)


class TestTheIntakeLandscapeSurvey(TestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def survey(self) -> LandscapeReport:
        with patch("teatree.core.intake.landscape_gather.code_host_from_overlay", return_value=_host()):
            return run_landscape(self.workspace, overlay_name=FACTORY_OVERLAY)

    def test_every_configured_repository_is_listed_alone_and_its_assigned_issue_reaches_the_survey(self) -> None:
        held = {FACTORY: [_issue(FACTORY_ISSUE, title="fix(gitlab): list per project")]}

        with GitLabWithoutGlobalIssueSearch(issues=held) as gitlab:
            survey = self.survey()

        assert "issues" not in gitlab.issue_routes
        assert set(gitlab.issue_routes) >= SCOPE_ISSUE_ROUTES
        assert survey["warnings"] == []
        assert FACTORY_ISSUE in {rec["issue_url"] for rec in survey["recommendations"]}

    def test_a_successful_survey_leaves_no_health_row(self) -> None:
        with GitLabWithoutGlobalIssueSearch():
            self.survey()

        assert not KnownIssue.objects.open().exists()

    def test_a_failed_survey_raises_one_health_row_naming_the_url_and_the_status(self) -> None:
        with GitLabWithoutGlobalIssueSearch() as gitlab:
            gitlab.failing_project = FACTORY
            for _ in range(2):
                with pytest.raises(LandscapeForgeReadError):
                    self.survey()

        (row,) = KnownIssue.objects.open()
        assert row.kind == "intake_survey_failed"
        assert row.overlay == FACTORY_OVERLAY
        assert "404" in row.summary
        assert FACTORY_ISSUES_URL in row.summary

    def test_a_failed_provision_survey_is_resolved_by_the_next_ambient_survey(self) -> None:
        ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY)

        with (
            GitLabWithoutGlobalIssueSearch() as gitlab,
            patch("teatree.core.intake.landscape_gather.code_host_from_overlay", return_value=_host()),
            patch.dict(os.environ, {"T3_OVERLAY_NAME": FACTORY_OVERLAY}),
        ):
            gitlab.failing_project = FACTORY
            persist_intake_landscape(ticket)
            assert KnownIssue.objects.open().get().overlay == FACTORY_OVERLAY
            gitlab.failing_project = ""
            run_landscape(self.workspace)

        assert not KnownIssue.objects.open().exists()

    def test_the_next_successful_survey_resolves_the_health_row(self) -> None:
        with GitLabWithoutGlobalIssueSearch() as gitlab:
            gitlab.failing_project = FACTORY
            with pytest.raises(LandscapeForgeReadError):
                self.survey()
            gitlab.failing_project = ""
            self.survey()

        assert not KnownIssue.objects.open().exists()


class TestThePlanningQueueListsEachScopeProjectAlone(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url=FACTORY_ISSUE)
        self.enterContext(patch("teatree.core.intake.landscape_gather.code_host_from_overlay", return_value=_host()))
        self.enterContext(
            patch(
                "teatree.core.intake.landscape_persist.worktree_root",
                return_value=Path(self.enterContext(tempfile.TemporaryDirectory())),
            )
        )
        self.enterContext(
            patch(
                "teatree.core.intake.landscape_persist.resolve_named_overlay_token",
                side_effect=lambda overlay, *, credential: ForgeTokenResolution(
                    credential, overlay, ForgeTokenState.TOKEN, "fixture-token"
                ),
            )
        )

    def queue_planning(self) -> None:
        self.stderr = StringIO()
        call_command("tasks", "create", self.ticket.pk, phase="planning", reason="plan #681", stderr=self.stderr)

    def test_a_planning_task_is_queued_once_the_survey_listed_each_scope_project_alone(self) -> None:
        assert LandscapeArtifact.latest_for(self.ticket) is None

        with GitLabWithoutGlobalIssueSearch() as gitlab:
            self.queue_planning()

        task = self.ticket.tasks.get()
        assert (task.phase, task.status) == ("planning", Task.Status.PENDING)
        assert LandscapeArtifact.objects.filter(ticket=self.ticket).count() == 1
        assert "issues" not in gitlab.issue_routes
        assert set(gitlab.issue_routes) >= SCOPE_ISSUE_ROUTES

    def test_a_refused_project_listing_refuses_the_planning_task_and_leaves_one_health_row(self) -> None:
        with GitLabWithoutGlobalIssueSearch() as gitlab:
            gitlab.failing_project, gitlab.failing_status = FACTORY, 400
            for _ in range(2):
                with pytest.raises(SystemExit) as refused:
                    self.queue_planning()
                assert refused.value.code == 1
                error = self.stderr.getvalue()
                assert "cannot queue planning without an intake landscape survey" in error
                assert FACTORY_ISSUES_URL in error
                assert "400" in error

        (row,) = KnownIssue.objects.open()
        assert (row.kind, row.overlay) == ("intake_survey_failed", FACTORY_OVERLAY)
        assert FACTORY_ISSUES_URL in row.summary
        assert "400" in row.summary
        assert not self.ticket.tasks.exists()
        assert LandscapeArtifact.latest_for(self.ticket) is None
        assert "issues" not in gitlab.issue_routes


@pytest.fixture(autouse=True)
def _configured_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.source_activity.actors.declared_identities_for_url", lambda _url: (BOT,))


class TestTheAssignedIssueSync(TestCase):
    def test_an_assigned_issue_in_scope_becomes_a_ticket_without_a_global_search(self) -> None:
        result = SyncResult()

        with GitLabWithoutGlobalIssueSearch(issues={FACTORY: [_issue(FACTORY_ISSUE)]}) as gitlab:
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))

        assert result.errors == []
        assert Ticket.objects.filter(issue_url=FACTORY_ISSUE).exists()
        paths = [f"projects/{slug}/issues" for slug in issue_project_slugs(get_overlay(FACTORY_OVERLAY))]
        assert gitlab.board_routes == gitlab.assignment_routes == paths

    def test_an_overlay_that_owns_no_repository_is_a_sync_error_and_sends_nothing(self) -> None:
        result = SyncResult()

        with GitLabWithoutGlobalIssueSearch() as gitlab:
            fetch_assigned_issues(_host(), result, overlay=None)

        assert [error for error in result.errors if "repository scope" in error]
        assert gitlab.issue_routes == []

    def test_the_sync_backend_scopes_the_listing_to_the_intake_projects(self) -> None:
        overlay = get_overlay(FACTORY_OVERLAY)

        with (
            GitLabWithoutGlobalIssueSearch(issues={FACTORY: [_issue(FACTORY_ISSUE)]}) as gitlab,
            patch.object(overlay.config, "get_gitlab_token", return_value=TOKEN),
            patch.object(overlay.config, "get_gitlab_username", return_value=BOT),
        ):
            result = GitLabSyncBackend().sync(overlay)

        assert result.errors == []
        assert Ticket.objects.filter(issue_url=FACTORY_ISSUE).exists()
        paths = [f"projects/{slug}/issues" for slug in issue_project_slugs(overlay)]
        assert gitlab.board_routes == gitlab.assignment_routes == paths


class TestTheMcpAssignedIssuesTool(TestCase):
    def test_gitlab_lists_each_repository_and_tracker_the_declaring_overlay_reads(self) -> None:
        overlay = get_overlay(FACTORY_OVERLAY)
        overlays = {FACTORY_OVERLAY: overlay}

        with (
            GitLabWithoutGlobalIssueSearch(issues={FACTORY: [_issue(FACTORY_ISSUE)]}) as gitlab,
            patch("teatree.mcp.server.get_all_overlays", return_value=overlays),
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value=overlays),
            patch.dict(FORGE_CLIENTS, {Service.GITLAB: ServiceClient(Service.GITLAB, lambda _name: _host(), "gitlab")}),
        ):
            async_to_sync(build_server().call_tool)("gitlab_issue_list_assigned", {"assignee": BOT})

        assert gitlab.issue_routes == [f"projects/{slug}/issues" for slug in issue_project_slugs(overlay)]


class _FollowupRepos(MetadataHooks):
    def __init__(self, repos: tuple[str, ...]) -> None:
        self.repos = repos

    @override
    def get_followup_repos(self) -> list[str]:
        return list(self.repos)


class _GitLabOverlay(OverlayBase):
    """A registered overlay that declares GitLab and owns the given repositories."""

    def __init__(self, *repos: str, api: str = ALPHA_API) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset({Service.GITLAB}), gitlab_url=api)
        bind_hooks(self, _FollowupRepos(repos))

    @override
    def get_repos(self) -> list[str]:
        return []

    @override
    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        return []


def assigned_issue_urls(overlays: dict[str, OverlayBase], build: Callable[[str], GitLabCodeHost | None]) -> list[str]:
    with (
        patch("teatree.mcp.server.get_all_overlays", return_value=overlays),
        patch("teatree.mcp.service_resolver.get_all_overlays", return_value=overlays),
        patch.dict(FORGE_CLIENTS, {Service.GITLAB: ServiceClient(Service.GITLAB, build, "gitlab")}),
    ):
        result = async_to_sync(build_server().call_tool)("gitlab_issue_list_assigned", {"assignee": BOT})
    assert isinstance(result, CallToolResult)
    assert isinstance(result.structured_content, dict)
    return [issue["web_url"] for issue in result.structured_content["result"]]


class TestTheMcpAssignedIssuesToolBindsEachOverlaysScopeToItsOwnClient(TestCase):
    def setUp(self) -> None:
        self.enterContext(declaring([entry("alpha-app", ALPHA), entry("beta-app", BETA)]))

    def test_an_empty_healthy_overlay_and_a_failed_overlay_are_not_successfully_empty(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN)}

        gitlab = GitLabWithoutGlobalIssueSearch()
        gitlab.failing_project = BETA
        with gitlab, pytest.raises(ToolError, match="beta-overlay"):
            self.assigned_issues(overlays, clients)

        assert gitlab.issue_routes == ["projects/acme/alpha-app/issues", "projects/acme/beta-app/issues"]

    def test_the_production_builder_binds_each_overlay_to_its_own_gitlab_host(self) -> None:
        alpha, beta = _GitLabOverlay(ALPHA), _GitLabOverlay(BETA)
        alpha.config = OverlayConfig(required_third_party_services=frozenset({Service.GITLAB}), code_host="gitlab")
        beta.config = OverlayConfig(required_third_party_services=frozenset({Service.GITLAB}), gitlab_url=BETA_API)
        overlays = {"alpha-overlay": alpha, "beta-overlay": beta}

        with (
            GitLabWithoutGlobalIssueSearch(issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(BETA_ISSUE)]}) as gitlab,
            patch("teatree.mcp.server.get_all_overlays", return_value=overlays),
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value=overlays),
            patch("teatree.core.forge_host_factory.get_overlay", side_effect=overlays.__getitem__),
            patch.object(alpha.config, "get_gitlab_token", return_value=TOKEN),
            patch.object(beta.config, "get_gitlab_token", return_value=BETA_TOKEN),
        ):
            gitlab.token_reading_project[BETA] = BETA_TOKEN
            result = async_to_sync(build_server().call_tool)("gitlab_issue_list_assigned", {"assignee": BOT})

        assert isinstance(result, CallToolResult)
        assert result.structured_content is not None
        assert [issue["web_url"] for issue in result.structured_content["result"]] == [
            "https://gitlab.com/acme/alpha-app/-/issues/1",
            "https://gitlab.beta.test/acme/beta-app/-/issues/2",
        ]
        assert [
            (request.url.host, listing["project"])
            for request in gitlab.requests
            if (listing := PROJECT_ISSUES.fullmatch(route(request)))
        ] == [("gitlab.com", "acme/alpha-app"), ("gitlab.beta.test", "acme/beta-app")]

    def assigned_issues(self, overlays: dict[str, OverlayBase], clients: dict[str, GitLabCodeHost | None]) -> list[str]:
        return assigned_issue_urls(overlays, clients.get)

    @staticmethod
    def listings(gitlab: GitLabWithoutGlobalIssueSearch) -> list[tuple[str, str, str]]:
        return [
            (request.url.host, request.headers["private-token"], listing["project"])
            for request in gitlab.requests
            if (listing := PROJECT_ISSUES.fullmatch(route(request)))
        ]

    def test_a_second_overlays_project_is_read_with_the_second_overlays_account_not_the_first(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN)}
        beta_issue = f"https://gitlab.com/{BETA}/-/issues/2"

        with GitLabWithoutGlobalIssueSearch(
            issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(beta_issue)]}
        ) as gitlab:
            gitlab.token_reading_project[BETA] = BETA_TOKEN
            urls = self.assigned_issues(overlays, clients)

        assert self.listings(gitlab) == [("gitlab.com", TOKEN, ALPHA), ("gitlab.com", BETA_TOKEN, BETA)]
        assert urls == [ALPHA_ISSUE, beta_issue]

    def test_an_unconfigured_second_overlays_project_is_never_asked(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA)}

        with GitLabWithoutGlobalIssueSearch(
            issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(BETA_ISSUE)]}
        ) as gitlab:
            urls = self.assigned_issues(overlays, {"alpha-overlay": _host(), "beta-overlay": None})

        assert self.listings(gitlab) == [("gitlab.com", TOKEN, ALPHA)]
        assert urls == [ALPHA_ISSUE]

    def test_a_separately_hosted_second_overlays_project_is_asked_on_its_own_host_only(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA, api=BETA_API)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN, api=BETA_API)}

        with GitLabWithoutGlobalIssueSearch(
            issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(BETA_ISSUE)]}
        ) as gitlab:
            urls = self.assigned_issues(overlays, clients)

        assert self.listings(gitlab) == [("gitlab.com", TOKEN, ALPHA), ("gitlab.beta.test", BETA_TOKEN, BETA)]
        assert urls == [ALPHA_ISSUE, BETA_ISSUE]

    def test_an_overlay_that_cannot_list_its_projects_reports_an_incomplete_listing(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN)}

        gitlab = GitLabWithoutGlobalIssueSearch(issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(BETA_ISSUE)]})
        gitlab.token_reading_project[BETA] = NOBODYS_TOKEN
        with (
            gitlab,
            self.assertLogs("teatree.mcp.services_forge", level="WARNING") as logs,
            pytest.raises(ToolError, match="beta-overlay"),
        ):
            self.assigned_issues(overlays, clients)

        assert gitlab.issue_routes == ["projects/acme/alpha-app/issues", "projects/acme/beta-app/issues"]
        assert [message for message in logs.output if "beta-overlay" in message]

    def test_every_overlay_failing_is_an_error_that_names_each_overlay(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(BETA)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN)}

        gitlab = GitLabWithoutGlobalIssueSearch()
        gitlab.token_reading_project.update({ALPHA: NOBODYS_TOKEN, BETA: NOBODYS_TOKEN})

        with gitlab, pytest.raises(ToolError) as raised:
            self.assigned_issues(overlays, clients)

        assert "alpha-overlay" in str(raised.value)
        assert "beta-overlay" in str(raised.value)

    def test_an_issue_in_a_project_two_overlays_both_own_is_returned_once(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), "beta-overlay": _GitLabOverlay(ALPHA)}
        clients = {"alpha-overlay": _host(), "beta-overlay": _host(BETA_TOKEN)}

        with GitLabWithoutGlobalIssueSearch(issues={ALPHA: [_issue(ALPHA_ISSUE)]}) as gitlab:
            urls = self.assigned_issues(overlays, clients)

        assert self.listings(gitlab) == [("gitlab.com", TOKEN, ALPHA), ("gitlab.com", BETA_TOKEN, ALPHA)]
        assert urls == [ALPHA_ISSUE]

    def test_without_a_configured_declaring_overlay_the_tool_names_the_missing_code_host(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA)}

        with (
            GitLabWithoutGlobalIssueSearch() as gitlab,
            pytest.raises(ToolError, match="No registered overlay declares a configured gitlab"),
        ):
            self.assigned_issues(overlays, {"alpha-overlay": None})

        assert gitlab.issue_routes == []


def _host_unless_beta(name: str) -> GitLabCodeHost:
    if name == "beta-overlay":
        msg = "credential store is locked"
        raise RuntimeError(msg)
    return _host()


class TestOneOverlaysFailureStaysWithThatOverlay(TestCase):
    def setUp(self) -> None:
        self.invalid_intake_overlay = get_overlay(FACTORY_OVERLAY)
        unreadable = ImproperlyConfigured("the tracker list cannot be read")
        self.enterContext(
            patch.object(self.invalid_intake_overlay, "get_issue_tracker_projects", side_effect=unreadable)
        )

    @staticmethod
    def recorded_failures(records: list[logging.LogRecord], overlay: str, step: str) -> list[str]:
        messages = [record.getMessage() for record in records]
        return [message for message in messages if overlay in message and step in message]

    def test_an_invalid_intake_configuration_reports_an_incomplete_listing(self) -> None:
        overlays = {"alpha-overlay": _GitLabOverlay(ALPHA), FACTORY_OVERLAY: self.invalid_intake_overlay}

        with (
            GitLabWithoutGlobalIssueSearch(issues={ALPHA: [_issue(ALPHA_ISSUE)]}) as gitlab,
            self.assertLogs("teatree.mcp.services_forge", level="WARNING") as logs,
            pytest.raises(ToolError, match="project scope"),
        ):
            assigned_issue_urls(overlays, {"alpha-overlay": _host(), FACTORY_OVERLAY: _host()}.get)

        assert gitlab.issue_routes == [f"projects/{ALPHA}/issues"]
        assert self.recorded_failures(logs.records, FACTORY_OVERLAY, "project scope")

    def test_a_failed_client_reports_incompleteness_and_still_lists_the_next_overlay(self) -> None:
        overlays = {"beta-overlay": _GitLabOverlay(BETA), "alpha-overlay": _GitLabOverlay(ALPHA)}

        with (
            GitLabWithoutGlobalIssueSearch(issues={ALPHA: [_issue(ALPHA_ISSUE)], BETA: [_issue(BETA_ISSUE)]}) as gitlab,
            self.assertLogs("teatree.mcp.services_forge", level="WARNING") as logs,
            pytest.raises(ToolError, match="client construction"),
        ):
            assigned_issue_urls(overlays, _host_unless_beta)

        assert gitlab.issue_routes == [f"projects/{ALPHA}/issues"]
        assert self.recorded_failures(logs.records, "beta-overlay", "client construction")

    def test_every_overlay_failing_is_an_error_naming_each_overlay_and_the_step_it_failed_at(self) -> None:
        overlays = {"beta-overlay": _GitLabOverlay(BETA), "alpha-overlay": _GitLabOverlay(ALPHA)}
        gitlab = GitLabWithoutGlobalIssueSearch()
        gitlab.token_reading_project[ALPHA] = NOBODYS_TOKEN

        with gitlab, pytest.raises(ToolError) as raised:
            assigned_issue_urls(overlays, _host_unless_beta)

        assert "beta-overlay (client construction: RuntimeError: credential store is locked)" in str(raised.value)
        assert "alpha-overlay (listing: " in str(raised.value)


class TestADeclaredTrackerIsReadLikeAnyOwnedRepository(TestCase):
    def setUp(self) -> None:
        self.registry = TeaTreeConfig(raw={"overlays": {FACTORY_OVERLAY: {}}})
        self.enterContext(patch("teatree.config.load_config", return_value=self.registry))
        reset_overlay_cache()
        self.addCleanup(reset_overlay_cache)

    def test_a_new_tracker_ticket_names_no_repository_whatever_its_routing_label(self) -> None:
        issue = _issue(TRACKER_ISSUE) | {"labels": ["backend", "ui"]}
        result = SyncResult()

        with (
            GitLabWithoutGlobalIssueSearch(issues={TRACKER: [issue]}),
            patch("teatree.forge_client.gitlab_issues.GitLabIssues.get") as tracker_read,
        ):
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))

        assert result.errors == []
        assert Ticket.objects.get(issue_url=TRACKER_ISSUE).repos == []
        tracker_read.assert_not_called()

    def test_a_second_sync_preserves_the_existing_tracker_ticket_scope(self) -> None:
        ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY, issue_url=TRACKER_ISSUE, repos=["example-client", "example-product"]
        )
        issue = _issue(TRACKER_ISSUE) | {"labels": ["backend", "ui"]}
        result = SyncResult()

        with GitLabWithoutGlobalIssueSearch(issues={TRACKER: [issue]}):
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))

        ticket.refresh_from_db()
        assert result.errors == []
        assert ticket.repos == ["example-client", "example-product"]

    def test_a_code_repository_issue_names_no_repository_until_its_plan_does(self) -> None:
        result = SyncResult()

        with GitLabWithoutGlobalIssueSearch(issues={BILLINGAPI: [_issue(BILLINGAPI_ISSUE.format(8))]}):
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))

        assert result.errors == []
        assert Ticket.objects.get(issue_url=BILLINGAPI_ISSUE.format(8)).repos == []

    def test_the_assigned_issue_sync_creates_a_ticket_for_an_issue_assigned_in_the_tracker(self) -> None:
        result = SyncResult()
        issue = _issue(TRACKER_ISSUE) | {"labels": ["backend", "ui"]}

        with GitLabWithoutGlobalIssueSearch(issues={TRACKER: [issue]}) as gitlab:
            fetch_assigned_issues(_host(), result, overlay=get_overlay(FACTORY_OVERLAY))

        assert result.errors == []
        assert Ticket.objects.filter(issue_url=TRACKER_ISSUE).exists()
        assert f"projects/{TRACKER}/issues" in gitlab.issue_routes

    def test_the_mcp_assigned_issues_tool_lists_the_tracker_with_the_owned_repositories_once(self) -> None:
        overlay = get_overlay(FACTORY_OVERLAY)
        overlays = {FACTORY_OVERLAY: overlay}

        with (
            GitLabWithoutGlobalIssueSearch(issues={TRACKER: [_issue(TRACKER_ISSUE)]}) as gitlab,
            patch("teatree.mcp.server.get_all_overlays", return_value=overlays),
            patch("teatree.mcp.service_resolver.get_all_overlays", return_value=overlays),
            patch.dict(FORGE_CLIENTS, {Service.GITLAB: ServiceClient(Service.GITLAB, lambda _name: _host(), "gitlab")}),
        ):
            async_to_sync(build_server().call_tool)("gitlab_issue_list_assigned", {"assignee": BOT})

        listed = dict.fromkeys((*owned_repo_slugs(overlay), TRACKER))
        assert gitlab.issue_routes == [f"projects/{slug}/issues" for slug in listed]


class TestANewlyAssignedIssueIsAdmittedWithinOneTick(TestCase):
    def test_the_factory_scanner_admits_an_issue_assigned_to_the_token_account_with_one_account_wide_query(
        self,
    ) -> None:
        with GitLabWithoutGlobalIssueSearch(issues={BILLINGAPI: [colleague_issue(61)]}) as gitlab:
            signals = scan(factory_scanner(limit=2, host=_host()))

        assert [(signal.kind, signal.payload["url"]) for signal in signals] == [
            ("issue_intake.admitted", BILLINGAPI_ISSUE.format(61))
        ]
        assert gitlab.issue_routes == ["issues"]

    def test_a_merely_labelled_issue_is_not_admitted(self) -> None:
        labelled = {**colleague_issue(62), "labels": ["backend"], "assignees": []}
        with GitLabWithoutGlobalIssueSearch(issues={BILLINGAPI: [labelled]}) as gitlab:
            signals = scan(factory_scanner(limit=2, host=_host()))

        assert signals == []
        assert gitlab.issue_routes == ["issues"]

    def test_one_tick_turns_the_assigned_issue_into_an_author_ticket_with_a_planning_task(self) -> None:
        with (
            GitLabWithoutGlobalIssueSearch(issues={BILLINGAPI: [colleague_issue(61)]}) as gitlab,
            patch("teatree.core.intake.landscape_gather.code_host_from_overlay", return_value=_host()),
        ):
            persist_agent_actions(dispatch(scan(factory_scanner(limit=2, host=_host()))))

        ticket = Ticket.objects.get(issue_url=BILLINGAPI_ISSUE.format(61))
        assert (ticket.role, ticket.overlay) == (Ticket.Role.AUTHOR, FACTORY_OVERLAY)
        assert list(ticket.tasks.values_list("phase", "status")) == [("planning", Task.Status.PENDING)]
        assert gitlab.issue_routes == ["issues"]
