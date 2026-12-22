import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from teatree.core import authoring_credential
from teatree.core.worktree import branch_classification as branches
from teatree.utils.secrets import SecretStoreError

BRANCH = "feature/a & b"
SHA = "a" * 40
MERGE_SHA = "b" * 40
MERGED = {"state": "merged", "source_branch": BRANCH, "sha": SHA, "merge_commit_sha": MERGE_SHA, "iid": 7}
PROBES = [branches._pr_merge_commit_sha, branches._merged_pr_head_sha, branches._branch_pr_is_merged]
type Probe = Callable[[str, str], str | bool]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "https://gitlab.com/group/project.git"], check=True
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    executable = shutil.which("git")
    assert executable is not None
    (tools / "git").symlink_to(executable)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setattr(authoring_credential, "gitlab_token_for_remote", lambda *_: "test-token")
    assert shutil.which("glab") is None
    branches.reset_forge_probe_cache()
    yield str(tmp_path)
    branches.reset_forge_probe_cache()


@pytest.mark.parametrize("probe", PROBES, ids=["merge-sha", "head-sha", "merged"])
@pytest.mark.parametrize(
    "answer",
    [
        "merged",
        "empty",
        "opened",
        "closed",
        "bad-json",
        "non-list",
        "bad-row",
        "wrong-branch",
        "missing-field",
        "null-field",
        "empty-field",
        "bad-field",
        "zero-iid",
        "string-iid",
        "http-error",
        "timeout",
    ],
)
def test_gitlab_merged_probes_use_authenticated_rest_without_glab(repo: str, probe: Probe, answer: str) -> None:
    seen: list[httpx.Request] = []

    def respond(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "gitlab.com"
        assert request.headers["PRIVATE-TOKEN"] == "test-token"
        if request.url.path == "/api/v4/projects/group/project":
            return httpx.Response(200, json={"id": 42, "path_with_namespace": "group/project", "path": "project"})
        assert request.url.path == "/api/v4/projects/42/merge_requests"
        assert dict(request.url.params) == {"state": "merged", "source_branch": BRANCH, "per_page": "1"}
        if answer == "timeout":
            message = "no answer"
            raise httpx.ReadTimeout(message, request=request)
        if answer == "bad-json":
            return httpx.Response(200, content=b"not json")
        payloads = {
            "empty": [],
            "opened": [{**MERGED, "state": "opened"}],
            "closed": [{**MERGED, "state": "closed"}],
            "non-list": {"error": "not a list"},
            "bad-row": [None],
            "wrong-branch": [{**MERGED, "source_branch": "another-branch"}],
            "missing-field": [{"state": "merged", "source_branch": BRANCH}],
            "null-field": [{**MERGED, "sha": None, "merge_commit_sha": None, "iid": None}],
            "empty-field": [{**MERGED, "sha": "", "merge_commit_sha": "", "iid": 0}],
            "bad-field": [{**MERGED, "sha": [], "merge_commit_sha": {}, "iid": True}],
            "zero-iid": [{**MERGED, "iid": 0}],
            "string-iid": [{**MERGED, "iid": "7"}],
        }
        return httpx.Response(500 if answer == "http-error" else 200, json=payloads.get(answer, [MERGED]))

    with (
        patch.object(httpx.HTTPTransport, "handle_request", respond),
        patch.object(branches, "probe_host_cli", side_effect=AssertionError("forge CLI must not run")),
    ):
        actual = probe(repo, BRANCH)
    valid = answer == "merged" or (answer in {"zero-iid", "string-iid"} and probe is not PROBES[2])
    assert actual == (
        (True if probe is PROBES[2] else MERGE_SHA if probe is PROBES[0] else SHA)
        if valid
        else (False if probe is PROBES[2] else "")
    )
    assert len(seen) == 2


@pytest.mark.parametrize("probe", PROBES)
@pytest.mark.parametrize("failure", ["missing", "secret"])
def test_missing_credentials_never_send_a_request(repo: str, probe: Probe, failure: str) -> None:
    with (
        patch.object(
            authoring_credential,
            "gitlab_token_for_remote",
            return_value="",
            side_effect=SecretStoreError("unavailable") if failure == "secret" else None,
        ),
        patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("no credential")),
        patch.object(branches, "probe_host_cli", side_effect=AssertionError("no CLI fallback")),
    ):
        assert not probe(repo, BRANCH)


@pytest.mark.parametrize("probe", PROBES)
@pytest.mark.parametrize(
    "remote",
    [
        "https://gitlab.com.other-host.example/group/project.git",
        "http://gitlab.com/group/project.git",
        "https://gitlab.com:444/group/project.git",
        "https://user@gitlab.com/group/project.git",
        "https://github.com/group/project.git",
    ],
)
def test_untrusted_remote_has_no_merge_proof_or_network_request(repo: str, probe: Probe, remote: str) -> None:
    subprocess.run(["git", "-C", repo, "remote", "set-url", "origin", remote], check=True)
    with patch.object(httpx.HTTPTransport, "handle_request", side_effect=AssertionError("untrusted remote")):
        assert not probe(repo, BRANCH)


@pytest.mark.parametrize("probe", PROBES)
def test_core_cache_reset_refreshes_merged_evidence(repo: str, probe: Probe) -> None:
    calls: list[str] = []

    def respond(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        data = {"id": 42, "path_with_namespace": "group/project", "path": "project"}
        return httpx.Response(200, json=[MERGED] if request.url.path.endswith("merge_requests") else data)

    with patch.object(httpx.HTTPTransport, "handle_request", respond):
        assert probe(repo, BRANCH)
        assert probe(repo, BRANCH)
        assert len(calls) == 2
        branches.reset_forge_probe_cache()
        assert probe(repo, BRANCH)
        assert len(calls) == 4
