"""Forge MR classifier verdicts and fail-loud transport behavior."""

from unittest.mock import MagicMock

import httpx
import pytest

from teatree.backends.gitlab import http_client as gitlab_http
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier, _classifier_head_sha

GH_URL = "https://github.com/team/project/pull/42"
GL_URL = "https://gitlab.example.com/team/group/project/-/merge_requests/7"
API_URL = "https://owned.gitlab.example/api/v4/projects/team%2Fgroup%2Fproject/merge_requests/7"


@pytest.fixture(autouse=True)
def _routed_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitlab_http, "client_for_url", lambda _url: httpx)

    def resolve(_url: str, *, credential: str) -> ForgeTokenResolution:
        return ForgeTokenResolution(credential, "owner", ForgeTokenState.TOKEN, token=f"routed-{credential}")

    monkeypatch.setattr("teatree.loop.scanners.slack_broadcast_mr_classifier.resolve_url_token", resolve)
    monkeypatch.setattr(
        "teatree.backends.gitlab.overlay_api.overlay_gitlab_base_url",
        lambda _name: "https://owned.gitlab.example/api/v4",
    )


def _response(payload: object, *, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload, request=httpx.Request("GET", API_URL))


class TestVerdicts:
    def test_open_gitlab_mr_binds_host_token_and_nested_project(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[tuple[str, dict[str, str]]] = []

        def get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
            calls.append((url, headers))
            return _response({"state": "opened", "upvotes": 0, "author": {"username": "colleague"}})

        monkeypatch.setattr("httpx.get", get)
        [state] = ForgeMrStateClassifier()([GL_URL])
        assert (state.merged, state.approved, state.author_username) == (False, False, "colleague")
        token = {"PRIVATE-TOKEN": "routed-gitlab_token"}
        assert calls == [(API_URL, token), (f"{API_URL}/approvals", token)]

    @pytest.mark.parametrize(
        ("approvals", "status", "approved"),
        [
            ({"approved_by": [{"user": {"username": "owner"}}], "approvals_left": 0}, 200, True),
            ({"approved_by": [{"user": {"username": "owner"}}], "approvals_left": 1}, 200, False),
            ({"approved_by": [], "approvals_left": 1}, 200, False),
            ({"message": "403 Forbidden"}, 403, None),
        ],
    )
    def test_open_gitlab_mr_is_approved_only_by_a_formal_approval_never_a_thumbs_up(
        self, monkeypatch: pytest.MonkeyPatch, approvals: dict[str, object], status: int, *, approved: bool | None
    ) -> None:
        def get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
            if url.endswith("/approvals"):
                return _response(approvals, status=status)
            return _response({"state": "opened", "upvotes": 3, "author": {"username": "colleague"}})

        monkeypatch.setattr("httpx.get", get)
        [state] = ForgeMrStateClassifier()([GL_URL])
        assert (state.merged, state.approved) == (False, approved)

    @pytest.mark.parametrize(
        ("approvals", "approved"),
        [
            ({"approved_by": [], "approvals_left": 0}, False),
            ({"approved_by": [{"user": {}}], "approvals_left": 0}, True),
        ],
    )
    def test_a_merged_mr_counts_as_approved_only_with_a_recorded_approval(
        self, monkeypatch: pytest.MonkeyPatch, approvals: dict[str, object], *, approved: bool
    ) -> None:
        def get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
            return _response(approvals if url.endswith("/approvals") else {"state": "merged"})

        monkeypatch.setattr("httpx.get", get)
        [state] = ForgeMrStateClassifier()([GL_URL])
        assert (state.merged, state.approved) == (True, approved)

    @pytest.mark.parametrize(
        ("state", "decision", "merged", "approved"),
        [("MERGED", {"count": 1}, True, True), ("OPEN", {"count": 0}, False, False), ("OPEN", {}, False, None)],
    )
    def test_a_github_pull_request_is_read_through_its_own_host(
        self,
        monkeypatch: pytest.MonkeyPatch,
        state: str,
        decision: dict[str, int],
        *,
        merged: bool,
        approved: bool | None,
    ) -> None:
        host = MagicMock()
        host.fetch_pr_merge_state.return_value = PrMergeState(state=state, merge_commit_oid="")
        left = 0 if approved else 1
        host.get_mr_approvals.return_value = {
            "approvals_left": left,
            "approved_by": [],
            "unresolved_resolvable": 0,
            **decision,
        }
        host.fetch_pr_ownership_facts.return_value = {"user": {"login": "example-person"}, "source_branch": "fix/x"}
        host.fetch_live_head_sha.return_value = "e" * 40
        monkeypatch.setattr("teatree.loop.scanners.slack_broadcast_mr_classifier.code_host_for_url", lambda _url: host)

        [read] = ForgeMrStateClassifier()([GH_URL])

        assert (read.merged, read.approved, read.author_username, read.head_sha) == (
            merged,
            approved,
            "example-person",
            "e" * 40,
        )
        assert read.forge_facts["source_branch"] == "fix/x"
        host.fetch_pr_merge_state.assert_called_once_with(slug="team/project", pr_id=42)

    def test_a_github_pull_request_no_login_can_read_is_a_scanner_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.loop.scanners.slack_broadcast_mr_classifier.code_host_for_url", lambda _url: None)
        with pytest.raises(ScannerError, match="no GitHub login"):
            ForgeMrStateClassifier()([GH_URL])

    def test_non_forge_url_is_a_deterministic_non_match(self) -> None:
        [state] = ForgeMrStateClassifier()(["https://example.com/not/an/mr"])
        assert (state.merged, state.approved) == (False, False)


class TestFailureIsNotAVerdict:
    def test_empty_route_never_uses_ambient_auth(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[object] = []
        monkeypatch.setattr(
            "teatree.loop.scanners.slack_broadcast_mr_classifier.resolve_url_token",
            lambda *_a, **_k: ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.UNSET),
        )
        monkeypatch.setattr("httpx.get", lambda *a, **k: calls.append((a, k)))
        with pytest.raises(ScannerError) as exc:
            ForgeMrStateClassifier()([GL_URL])
        assert exc.value.error_class is ScannerErrorClass.AUTH
        assert calls == []

    def test_token_state_with_empty_value_is_auth_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[object] = []
        monkeypatch.setattr(
            "teatree.loop.scanners.slack_broadcast_mr_classifier.resolve_url_token",
            lambda *_a, **_k: ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.TOKEN, token=""),
        )
        monkeypatch.setattr("httpx.get", lambda *a, **k: calls.append((a, k)))
        with pytest.raises(ScannerError) as exc:
            ForgeMrStateClassifier()([GL_URL])
        assert exc.value.error_class is ScannerErrorClass.AUTH
        assert calls == []

    @pytest.mark.parametrize(
        ("status", "error_class"),
        [
            (401, ScannerErrorClass.AUTH),
            (403, ScannerErrorClass.AUTH),
            (429, ScannerErrorClass.RATE_LIMIT),
            (404, ScannerErrorClass.UNKNOWN),
            (500, ScannerErrorClass.NETWORK),
        ],
    )
    def test_gitlab_http_error_class(
        self, monkeypatch: pytest.MonkeyPatch, status: int, error_class: ScannerErrorClass
    ) -> None:
        monkeypatch.setattr("httpx.get", lambda *a, **k: _response({"message": "failed"}, status=status))
        with pytest.raises(ScannerError) as exc:
            ForgeMrStateClassifier()([GL_URL])
        assert exc.value.error_class is error_class

    def test_gitlab_network_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(*_a: object, **_k: object) -> httpx.Response:
            detail = "offline"
            raise httpx.ConnectError(detail)

        monkeypatch.setattr("httpx.get", fail)
        with pytest.raises(ScannerError) as exc:
            ForgeMrStateClassifier()([GL_URL])
        assert exc.value.error_class is ScannerErrorClass.NETWORK

    @pytest.mark.parametrize("body", ["not json at all", "[]", ""])
    def test_gitlab_unreadable_payload(self, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
        response = httpx.Response(200, content=body, request=httpx.Request("GET", API_URL))
        monkeypatch.setattr("httpx.get", lambda *a, **k: response)
        with pytest.raises(ScannerError) as exc:
            ForgeMrStateClassifier()([GL_URL])
        assert exc.value.error_class is ScannerErrorClass.UNKNOWN


class TestClassifierHeadSha:
    def test_prefers_top_level_and_falls_back_to_diff_refs(self) -> None:
        assert _classifier_head_sha({"sha": "top123"}, key="sha") == "top123"
        assert _classifier_head_sha({"diff_refs": {"head_sha": "nested456"}}, key="sha") == "nested456"
        assert _classifier_head_sha({}, key="sha") == ""
