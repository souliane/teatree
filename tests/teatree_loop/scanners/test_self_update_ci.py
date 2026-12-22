"""Tests for :mod:`teatree.loop.scanners.self_update_ci` — the default-branch CI verdict.

The verdict is four-way (green / red / pending / unknown). ``unknown`` is the catch-all for
anything we cannot positively assert green (an origin on no known forge, an unresolvable slug, an
HTTP failure, no gating pipeline on the commit) — and ``unknown`` is a skip, never a proceed.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import teatree.backends.gitlab.http_client as gitlab_http
import teatree.loop.scanners.self_update_ci as ci_mod
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.self_update_ci import (
    CiVerdict,
    ForgeMainCiStatus,
    GitHubMainCiStatus,
    GitLabMainCiStatus,
    _classify_pipelines,
)
from teatree.utils import git_default_branch


@pytest.fixture(autouse=True)
def _routed_forge_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    def _resolve(_repo: str, *, credential: str) -> ForgeTokenResolution:
        return ForgeTokenResolution(credential, "owner", ForgeTokenState.TOKEN, token=f"routed-{credential}")

    monkeypatch.setattr(ci_mod, "resolve_repo_token", _resolve)


def _fake_gitlab_http(monkeypatch: pytest.MonkeyPatch, *, stdout: str, status: int = 200) -> list[str]:
    issued: list[str] = []
    monkeypatch.setattr(gitlab_http, "client_for_url", lambda _url: httpx)

    def get(url: str, **_kw: object) -> httpx.Response:
        issued.append(url)
        return httpx.Response(status, content=stdout, request=httpx.Request("GET", url))

    monkeypatch.setattr("httpx.get", get)
    return issued


def _pipeline(pipeline_id: int, source: str, status: str) -> dict[str, object]:
    return {"id": pipeline_id, "source": source, "status": status}


class TestClassifyPipelines:
    def test_green_when_the_commit_push_pipeline_succeeded(self) -> None:
        assert _classify_pipelines([_pipeline(2, "push", "success")]) is CiVerdict.GREEN

    def test_red_when_the_commit_push_pipeline_failed(self) -> None:
        assert _classify_pipelines([_pipeline(2, "push", "failed")]) is CiVerdict.RED

    def test_pending_while_the_pipeline_runs(self) -> None:
        assert _classify_pipelines([_pipeline(2, "push", "running")]) is CiVerdict.PENDING

    def test_manual_is_pending_not_green(self) -> None:
        # A blocked-manual pipeline has not run its later stages yet.
        assert _classify_pipelines([_pipeline(2, "push", "manual")]) is CiVerdict.PENDING

    def test_a_pipeline_every_job_of_which_was_skipped_is_settled(self) -> None:
        assert _classify_pipelines([_pipeline(2, "push", "skipped")]) is CiVerdict.GREEN

    def test_newest_gating_pipeline_wins(self) -> None:
        older, newer = _pipeline(1, "push", "failed"), _pipeline(9, "push", "success")
        assert _classify_pipelines([older, newer]) is CiVerdict.GREEN

    def test_scheduled_pipelines_are_not_the_commit_gate(self) -> None:
        # The nightly eval lanes run on ref=main. Reading one of their failures as a
        # red main is a refusal that never clears — the very shape this module fixes.
        assert _classify_pipelines([_pipeline(9, "schedule", "failed")]) is CiVerdict.UNKNOWN

    def test_unknown_when_no_pipeline_ran_on_the_commit(self) -> None:
        assert _classify_pipelines([]) is CiVerdict.UNKNOWN


def _on_gitlab(monkeypatch: pytest.MonkeyPatch, *, upstream_sha: str = "abc123") -> None:
    monkeypatch.setattr(ci_mod.git, "remote_url", lambda **_k: "git@gitlab.com:ns/group/repo.git")
    monkeypatch.setattr(ci_mod.git, "remote_slug", lambda **_k: "ns/group/repo")
    monkeypatch.setattr(git_default_branch, "default_branch", lambda *_a, **_k: "main")
    monkeypatch.setattr(
        ci_mod, "run_allowed_to_fail", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=upstream_sha)
    )


class TestGitLabMainCiStatusVerdict:
    def test_empty_route_never_inherits_ambient_glab(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        calls: list[object] = []
        monkeypatch.setenv("GITLAB_TOKEN", "ambient-token")
        monkeypatch.setattr("httpx.get", lambda *a, **k: calls.append((a, k)))
        monkeypatch.setattr(
            ci_mod,
            "resolve_repo_token",
            lambda *_a, **_k: ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.UNSET),
        )

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN
        assert calls == []

    def test_green_from_the_commits_own_pipeline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout=json.dumps([_pipeline(3, "push", "success")]))

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.GREEN

    def test_a_success_on_another_ref_cannot_clear_a_failed_default_branch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _on_gitlab(monkeypatch)
        branch = "release/stable"
        monkeypatch.setattr(git_default_branch, "default_branch", lambda *_a, **_k: branch)
        main = {**_pipeline(2, "push", "failed"), "ref": branch, "sha": "abc123"}
        other = {**_pipeline(3, "push", "success"), "ref": "experiment", "sha": "abc123"}
        monkeypatch.setattr(gitlab_http, "client_for_url", lambda _url: httpx)

        def get(url: str, **_kw: object) -> httpx.Response:
            req = httpx.Request("GET", url)
            rows = [main] if req.url.params.get("ref") == branch else [main, other]
            return httpx.Response(200, json=rows, request=req)

        monkeypatch.setattr(httpx, "get", get)
        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.RED

    def test_scheduled_runs_cannot_hide_a_later_page_of_default_branch_evidence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _on_gitlab(monkeypatch)
        monkeypatch.setattr(gitlab_http, "client_for_url", lambda _url: httpx)

        def get(url: str, **_kw: object) -> httpx.Response:
            req = httpx.Request("GET", url)
            if req.url.params.get("page") == "2" or req.url.params.get("source") == "push":
                return httpx.Response(200, json=[_pipeline(3, "push", "failed")], request=req)
            return httpx.Response(
                200, json=[_pipeline(4, "schedule", "success")], headers={"X-Next-Page": "2"}, request=req
            )

        monkeypatch.setattr(httpx, "get", get)
        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.RED

    def test_a_skipped_main_pipeline_lets_the_pull_proceed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout=json.dumps([_pipeline(3, "push", "skipped")]))

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.GREEN

    def test_query_is_keyed_on_the_sha_the_pull_would_land_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch, upstream_sha="deadbeef")
        issued = _fake_gitlab_http(monkeypatch, stdout="[]")

        GitLabMainCiStatus().verdict(repo=Path("/x"))

        assert "sha=deadbeef" in issued[0]
        assert "projects/ns%2Fgroup%2Frepo/pipelines" in issued[0]

    def test_malformed_pipeline_entries_do_not_hide_valid_evidence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout=json.dumps([None, _pipeline(3, "push", "success")]))

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.GREEN

    def test_the_default_branch_falls_back_to_main_when_it_cannot_be_resolved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ci_mod.git, "remote_slug", lambda **_k: "ns/group/repo")

        def _unresolvable(*_a: object, **_k: object) -> str:
            raise RuntimeError

        asked: list[list[str]] = []

        def _rev_parse(argv: list[str], **_k: object) -> SimpleNamespace:
            asked.append(argv)
            return SimpleNamespace(returncode=0, stdout="abc123\n")

        monkeypatch.setattr(git_default_branch, "default_branch", _unresolvable)
        monkeypatch.setattr(ci_mod, "run_allowed_to_fail", _rev_parse)
        _fake_gitlab_http(monkeypatch, stdout=json.dumps([_pipeline(3, "push", "success")]))

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.GREEN
        assert asked == [["git", "rev-parse", "origin/main"]]

    def test_unknown_when_the_upstream_sha_is_unresolvable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch, upstream_sha="")

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN

    def test_unknown_when_http_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout="", status=503)

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN

    def test_unknown_on_an_unparsable_body(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout="not json")

        assert GitLabMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN


class TestForgeMainCiStatusRouting:
    def test_a_gitlab_origin_gets_a_real_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The regression: before per-forge routing this repo's own origin resolved to
        # no GitHub slug, so every tick was a fail-closed UNKNOWN and the clone never
        # advanced. Revert the routing and this assertion goes red.
        _on_gitlab(monkeypatch)
        _fake_gitlab_http(monkeypatch, stdout=json.dumps([_pipeline(3, "push", "success")]))

        assert ForgeMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.GREEN

    def test_a_github_origin_gets_its_verdict_from_the_github_reader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ci_mod.git, "remote_url", lambda **_k: "https://github.com/o/r")
        github = SimpleNamespace(verdict=lambda *, repo: CiVerdict.PENDING)

        assert ForgeMainCiStatus(github=github).verdict(repo=Path("/x")) is CiVerdict.PENDING

    def test_unknown_for_an_unrecognised_forge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ci_mod.git, "remote_url", lambda **_k: "git@example.invalid:x/y.git")

        assert ForgeMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN


SHA = "c" * 40


def _check(conclusion: str, *, status: str = "COMPLETED") -> dict[str, object]:
    return {"__typename": "CheckRun", "name": "test", "status": status, "conclusion": conclusion}


class TestGitHubMainCiStatus:
    @pytest.mark.parametrize(
        ("rollup", "expected"),
        [
            ([_check("SUCCESS")], CiVerdict.GREEN),
            ([_check("FAILURE")], CiVerdict.RED),
            ([_check("", status="IN_PROGRESS")], CiVerdict.PENDING),
            ([ROLLUP_QUERY_FAILED], CiVerdict.UNKNOWN),
        ],
    )
    def test_the_required_checks_of_the_commit_a_pull_would_land_on_decide(
        self, monkeypatch: pytest.MonkeyPatch, rollup: list[dict[str, object]], expected: CiVerdict
    ) -> None:
        monkeypatch.setattr(ci_mod, "_upstream_target", lambda _repo: ("main", SHA))
        monkeypatch.setattr(ci_mod.git, "remote_slug", lambda **_k: "o/r")
        monkeypatch.setattr(git_default_branch, "default_branch", lambda *_a, **_k: "main")
        asked: list[tuple[str, str, str, str]] = []

        def read(slug: str, branch: str, sha: str, *, token: str) -> list[dict[str, object]]:
            asked.append((slug, branch, sha, token))
            return rollup

        monkeypatch.setattr(ci_mod, "required_commit_rollup", read)

        assert GitHubMainCiStatus().verdict(repo=Path("/x")) is expected
        assert asked == [("o/r", "main", SHA, "routed-github_token")]

    def test_required_checks_use_the_branch_whose_sha_was_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        branches = iter(("release", "later-default"))
        monkeypatch.setattr(git_default_branch, "default_branch", lambda *_a, **_k: next(branches))
        monkeypatch.setattr(ci_mod, "run_allowed_to_fail", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=SHA))
        monkeypatch.setattr(ci_mod.git, "remote_slug", lambda **_k: "o/r")
        monkeypatch.setattr(ci_mod, "read_token", lambda *_a, **_k: "test-token")
        pairs = []

        def rollup(_slug: str, branch: str, sha: str, *, token: str) -> list:
            pairs.append((branch, sha))
            return []

        monkeypatch.setattr(ci_mod, "required_commit_rollup", rollup)
        GitHubMainCiStatus().verdict(repo=Path("/x"))
        assert pairs == [("release", SHA)]

    def test_no_read_token_is_unknown_and_reads_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ci_mod, "_upstream_target", lambda _repo: ("main", SHA))
        monkeypatch.setattr(ci_mod.git, "remote_slug", lambda **_k: "o/r")
        monkeypatch.setattr(ci_mod, "read_token", lambda _slug, *, bot_token: "")
        monkeypatch.setattr(ci_mod, "required_commit_rollup", lambda *_a, **_k: pytest.fail("read without a token"))

        assert GitHubMainCiStatus().verdict(repo=Path("/x")) is CiVerdict.UNKNOWN
