"""Behaviour tests for the forge read MCP tools.

Each new tool rides an existing :class:`~teatree.core.backend_protocols.CodeHostBackend`
method (no protocol change), resolved through the same ``_forge_client`` seam the
shipped forge reads use. A scripted fake backend keeps the tools hermetic — no
``glab`` binary, no network — while proving each tool forwards the right
arguments and keeps each read's declared output contract.
"""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.backends.types import Service
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED, ApprovalState, DraftState, PrMergeState, PrOpenState
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp.access import Caller, CallerKind, acting_as
from teatree.mcp.server import build_server
from teatree.types import AskerLevel, RawAPIDict
from tests._declared_repos import declaring, entry
from tests._overlay_hooks import StubOverlay, bind_hooks
from tests.teatree_mcp._call_tool_result import structured as _structured


class _ForgeOverlay(StubOverlay):
    def __init__(self, service: Service) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset({service}))
        bind_hooks(self, ConnectorHooks())


class _FakeForge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.checks: list[RawAPIDict] = []
        self.search_results: list[dict[str, Any]] = []

    def search_open_issues(self, *, repo: str, query: str) -> list[dict[str, Any]]:
        self.calls.append(("search_open_issues", {"repo": repo, "query": query}))
        return self.search_results

    def list_my_merged_prs(self, *, author: str, updated_after: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list_my_merged_prs", {"author": author, "updated_after": updated_after}))
        return [{"number": 3, "author": author, "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/3"}]

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        self.calls.append(("get_pr_open_state", {"pr_url": pr_url}))
        return PrOpenState.OPEN

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        self.calls.append(("fetch_pr_merge_state", {"slug": slug, "pr_id": pr_id}))
        return PrMergeState(state="OPEN", merge_commit_oid="")

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        self.calls.append(("fetch_pr_draft_state", {"slug": slug, "pr_id": pr_id}))
        return DraftState.NOT_DRAFT

    def get_pr_author(self, *, pr_url: str) -> str:
        self.calls.append(("get_pr_author", {"pr_url": pr_url}))
        return "alice"

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        self.calls.append(("get_mr_approvals", {"repo": repo, "pr_iid": pr_iid}))
        return ApprovalState(approvals_left=1, approved_by=["reviewer"], unresolved_resolvable=2)

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[dict[str, Any]]:
        self.calls.append(("list_prs", {"repo": repo, "state": state, "author": author}))
        return [{"number": 5, "title": "open pr"}]

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[dict[str, Any]]:
        self.calls.append(("get_pr_diff", {"repo": repo, "pr_iid": pr_iid}))
        return [{"path": "a.py", "additions": 3, "deletions": 1}]

    def list_pr_commits(self, *, repo: str, pr_iid: int) -> list[dict[str, Any]]:
        self.calls.append(("list_pr_commits", {"repo": repo, "pr_iid": pr_iid}))
        return [{"sha": "abc123", "message": "fix things"}]

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        self.calls.append(("checks", {"slug": slug, "pr_id": pr_id}))
        return self.checks

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return "123abc"

    def get_repo(self, *, repo: str) -> dict[str, Any]:
        self.calls.append(("get_repo", {"repo": repo}))
        if repo == "acme/missing":
            return {"error": f"Could not resolve project: {repo}"}
        return {"default_branch": "main", "path_with_namespace": repo}


def _call(tool: str, args: dict[str, Any], fake: _FakeForge) -> Any:
    with (
        acting_as(Caller(key="reader", role=AskerLevel.COLLEAGUE, kind=CallerKind.PERSON, source="test")),
        patch("teatree.mcp.server.get_all_overlays", return_value={"a": _ForgeOverlay(Service(tool.split("_", 1)[0]))}),
        patch("teatree.mcp.services_forge._forge_client", return_value=fake),
    ):
        result = async_to_sync(build_server().call_tool)(tool, args)
    return _structured(result)


class TestForgeReadTools(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            declaring(
                [
                    entry(name, project, forge=forge, product_workflow=True)
                    for forge in ("github", "gitlab")
                    for name, project in ((f"widgets-{forge}", "acme/widgets"), (f"missing-{forge}", "acme/missing"))
                ]
            )
        )

    def test_issue_search_bounds_and_projects_the_listed_fields(self) -> None:
        issue_url = "https://gitlab.com/acme/widgets/-/issues/"
        fake = _FakeForge()
        fake.search_results = [
            {
                "iid": number,
                "title": f"issue {number}",
                "web_url": f"{issue_url}{number}",
                "state": "opened",
                "updated_at": "2026-10-01T00:00:00Z",
                "body": "large body " * 500,
                "labels": ["private"],
            }
            for number in range(1, 31)
        ]

        result = _call("gitlab_issue_search", {"repo": "acme/widgets", "query": "issue"}, fake)

        assert result["truncated"] is True
        assert len(result["issues"]) == 10
        for number, issue in enumerate(result["issues"], start=1):
            assert issue == {
                "number": number,
                "title": f"issue {number}",
                "url": f"{issue_url}{number}",
                "state": "opened",
                "updated_at": "2026-10-01T00:00:00Z",
            }

    def test_issue_search_forwards_repo_and_query_and_uses_iid_and_web_url(self) -> None:
        fake = _FakeForge()
        fake.search_results = [
            {
                "iid": 17,
                "title": "a GitLab issue",
                "web_url": "https://gitlab.com/acme/widgets/-/issues/17",
                "state": "opened",
                "updated_at": "2026-10-01T00:00:00Z",
            }
        ]

        result = _call("gitlab_issue_search", {"repo": "acme/widgets", "query": "issue"}, fake)

        assert result["issues"] == [
            {
                "number": 17,
                "title": "a GitLab issue",
                "url": "https://gitlab.com/acme/widgets/-/issues/17",
                "state": "opened",
                "updated_at": "2026-10-01T00:00:00Z",
            }
        ]
        assert result["truncated"] is False
        assert fake.calls[-1] == ("search_open_issues", {"repo": "acme/widgets", "query": "issue"})

    def test_issue_search_truncation_boundary(self) -> None:
        for count in (0, 9, 10, 11):
            with self.subTest(count=count):
                fake = _FakeForge()
                fake.search_results = [
                    {"iid": number, "title": "issue", "web_url": f"https://gitlab.com/acme/widgets/-/issues/{number}"}
                    for number in range(count)
                ]

                result = _call("gitlab_issue_search", {"repo": "acme/widgets", "query": "issue"}, fake)

                assert len(result["issues"]) == min(count, 10)
                assert result["truncated"] is (count > 10)

    def test_my_merged_prs_forwards_author_and_window(self) -> None:
        fake = _FakeForge()
        result = _call(
            "gitlab_my_merged_prs",
            {"author": "alice", "updated_after": "2026-01-01"},
            fake,
        )

        assert result == [
            {"number": 3, "author": "alice", "web_url": "https://gitlab.com/acme/widgets/-/merge_requests/3"}
        ]
        assert fake.calls[0] == ("list_my_merged_prs", {"author": "alice", "updated_after": "2026-01-01"})

    def test_pr_get_composes_the_five_backend_reads(self) -> None:
        fake = _FakeForge()
        result = _call(
            "gitlab_pr_get",
            {"repo": "acme/widgets", "pr_iid": 42, "pr_url": "https://gitlab.com/acme/widgets/-/merge_requests/42"},
            fake,
        )

        assert result["open_state"] == "open"
        assert result["state"] == "OPEN"
        assert result["merged"] is False
        # Tri-state like its ``open_state`` sibling: a boolean could not tell an
        # agent reading this snapshot that the forge never answered.
        assert result["draft"] == "not_draft"
        assert result["author"] == "alice"
        assert result["approvals_left"] == 1
        assert result["approved_by"] == ["reviewer"]
        assert result["unresolved_resolvable"] == 2

    def test_pr_list_forwards_repo_state_and_author(self) -> None:
        fake = _FakeForge()
        result = _call(
            "gitlab_pr_list",
            {"repo": "acme/widgets", "state": "open", "author": "alice"},
            fake,
        )

        assert result == [{"number": 5, "title": "open pr"}]
        assert fake.calls[-1] == ("list_prs", {"repo": "acme/widgets", "state": "open", "author": "alice"})

    def test_pr_list_defaults_state_and_author_to_empty(self) -> None:
        fake = _FakeForge()
        _call("gitlab_pr_list", {"repo": "acme/widgets"}, fake)

        assert fake.calls[-1] == ("list_prs", {"repo": "acme/widgets", "state": "", "author": ""})

    def test_the_ci_tools_report_the_merge_verdict_for_the_requested_pr(self) -> None:
        fake = _FakeForge()
        args = {"repo": "acme/widgets", "pr_iid": 42}
        with patch.object(
            CodeHostQuery, "required_checks", autospec=True, side_effect=CodeHostQuery.required_checks
        ) as read:
            fake.checks = [{"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"}]
            assert _call("github_pr_checks", args, fake) == {"status": "failed", "failing_checks": ["tests"]}
            fake.checks = [{"id": 7, "sha": "123abc", "status": "running"}]
            assert _call("gitlab_pr_checks", args, fake) == {"status": "pending", "failing_checks": []}

        assert read.call_count == 2
        assert [args for name, args in fake.calls if name == "checks"] == [{"slug": "acme/widgets", "pr_id": 42}] * 2

    def test_a_forge_that_could_not_read_ci_reports_it(self) -> None:
        fake = _FakeForge()
        fake.checks = [ROLLUP_QUERY_FAILED]
        for service in (Service.GITLAB, Service.GITHUB):
            assert _call(f"{service}_pr_checks", {"repo": "acme/widgets", "pr_iid": 3}, fake) == {
                "status": "unreadable",
                "failing_checks": [],
            }

    def test_pr_diff_forwards_repo_and_pr(self) -> None:
        fake = _FakeForge()
        result = _call("gitlab_pr_diff", {"repo": "acme/widgets", "pr_iid": 42}, fake)

        assert result == [{"path": "a.py", "additions": 3, "deletions": 1}]
        assert fake.calls[-1] == ("get_pr_diff", {"repo": "acme/widgets", "pr_iid": 42})

    def test_pr_commits_forwards_repo_and_pr(self) -> None:
        fake = _FakeForge()
        result = _call("gitlab_pr_commits", {"repo": "acme/widgets", "pr_iid": 42}, fake)

        assert result == [{"sha": "abc123", "message": "fix things"}]
        assert fake.calls[-1] == ("list_pr_commits", {"repo": "acme/widgets", "pr_iid": 42})

    def test_repo_get_returns_metadata(self) -> None:
        fake = _FakeForge()
        result = _call("gitlab_repo_get", {"repo": "acme/widgets"}, fake)

        assert result == {"default_branch": "main", "path_with_namespace": "acme/widgets"}
        assert fake.calls[0] == ("get_repo", {"repo": "acme/widgets"})

    def test_a_read_of_an_unknown_project_path_fails_naming_it_instead_of_returning_an_empty_list(self) -> None:
        fake = _FakeForge()
        for tool, args in (
            ("gitlab_pr_list", {"repo": "acme/missing"}),
            ("gitlab_pr_diff", {"repo": "acme/missing", "pr_iid": 1}),
            ("gitlab_pr_commits", {"repo": "acme/missing", "pr_iid": 1}),
            ("gitlab_issue_search", {"repo": "acme/missing", "query": "x"}),
        ):
            with self.subTest(tool=tool), pytest.raises(ToolError, match="Could not resolve project: acme/missing"):
                _call(tool, args, fake)

        assert [name for name, _arguments in fake.calls if name != "get_repo"] == []

    def test_repo_get_unknown_repo_returns_structured_error(self) -> None:
        fake = _FakeForge()
        result = _call("gitlab_repo_get", {"repo": "acme/missing"}, fake)

        assert result == {"error": "Could not resolve project: acme/missing"}
