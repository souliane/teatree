"""The live CI read at ONE head: a GitLab merge request's head pipeline, a GitHub pull request's required checks."""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED
from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE, LiveChecksRead
from teatree.core.review.head_workflow_runs import live_checks_at

_HEAD = "a" * 40

_GITLAB_SLUG = "example-group/example-client"
_MR_ID = 90
_MR_PIPELINES_ENDPOINT = f"projects/example-group%2Fexample-client/merge_requests/{_MR_ID}/pipelines"


class _FakeGitlabClient:
    """A ``GitLabAPI`` stand-in: one scripted answer (or failure) for the MR pipelines read."""

    def __init__(self, pipelines: object) -> None:
        self._pipelines = pipelines
        self.get_calls: list[str] = []

    def get_json(self, endpoint: str) -> object:
        self.get_calls.append(endpoint)
        if isinstance(self._pipelines, Exception):
            raise self._pipelines
        return self._pipelines


def _pipeline(**overrides: object) -> dict[str, object]:
    pipeline: dict[str, object] = {"id": 2001, "sha": _HEAD, "ref": "feature", "source": "push", "status": "success"}
    pipeline.update(overrides)
    return pipeline


def _read_gitlab_head(pipelines: object, *, head_sha: str = _HEAD) -> tuple[LiveChecksRead, _FakeGitlabClient]:
    client = _FakeGitlabClient(pipelines)
    host = SimpleNamespace(fetch_required_checks_rollup=GitLabApiMergeRpc(client).fetch_required_checks_rollup)
    provider = SimpleNamespace(build_gitlab_host=lambda **_: host)
    with patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider):
        reading = live_checks_at(slug=_GITLAB_SLUG, head_sha=head_sha, host_kind="gitlab", pr_id=_MR_ID)
    return reading, client


class TestLiveChecksAtOnGitlab:
    def test_a_successful_head_pipeline_is_green(self) -> None:
        reading, client = _read_gitlab_head([_pipeline(id=2002, status="success")])

        assert reading.status == "green"
        assert "2002" in reading.detail
        assert client.get_calls == [_MR_PIPELINES_ENDPOINT]

    def test_a_failed_head_pipeline_is_failed(self) -> None:
        reading, _ = _read_gitlab_head([_pipeline(status="failed")])

        assert reading.status == "failed"
        assert reading.is_failed

    @pytest.mark.parametrize("status", ["running", "pending", "created"])
    def test_an_unfinished_head_pipeline_is_pending(self, status: str) -> None:
        reading, _ = _read_gitlab_head([_pipeline(status=status)])

        assert reading.status == "pending"

    def test_only_the_pipeline_at_the_asked_head_speaks(self) -> None:
        stale_failure = _pipeline(id=1999, sha="b" * 40, status="failed")

        reading, _ = _read_gitlab_head([stale_failure, _pipeline(status="success")])

        assert reading.status == "green"

    @pytest.mark.parametrize(
        ("pipelines", "why"),
        [
            ([], "no pipeline"),
            ([_pipeline(sha="b" * 40)], "no pipeline"),
            ([_pipeline(status="canceled")], "canceled"),
            (httpx.ConnectError("forge unreachable"), "could not be read"),
            ({"message": "404 Not Found"}, "could not be read"),
        ],
    )
    def test_everything_else_is_unreadable_never_a_verdict(self, pipelines: object, why: str) -> None:
        reading, _ = _read_gitlab_head(pipelines)

        assert reading.status == CHECKS_UNREADABLE
        assert why in reading.detail

    def test_a_forge_that_cannot_be_built_is_unreadable_not_raised(self) -> None:
        with patch("teatree.core.merge.ci_rollup.get_backend_provider", side_effect=RuntimeError("no backends app")):
            reading = live_checks_at(slug=_GITLAB_SLUG, head_sha=_HEAD, host_kind="gitlab", pr_id=_MR_ID)

        assert reading.status == CHECKS_UNREADABLE

    def test_a_forge_without_a_transport_is_unreadable_never_a_verdict(self) -> None:
        host_kind = ""
        with patch("teatree.core.merge.ci_rollup.get_backend_provider", side_effect=AssertionError("GitLab route")):
            reading = live_checks_at(slug=_GITLAB_SLUG, head_sha=_HEAD, host_kind=host_kind, pr_id=_MR_ID)

        assert reading.status == CHECKS_UNREADABLE
        assert "not a supported forge" in reading.detail


_PASSED = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}
_RED = {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}


@pytest.mark.parametrize(
    ("live_head", "rollup", "status"),
    [
        (_HEAD, [_PASSED], "green"),
        (_HEAD, [_RED], "failed"),
        (_HEAD, [{"__typename": "StatusContext", "context": "deploy", "state": "EXPECTED"}], "pending"),
        ("b" * 40, [_PASSED], CHECKS_UNREADABLE),
        (_HEAD, [ROLLUP_QUERY_FAILED], CHECKS_UNREADABLE),
    ],
)
def test_a_github_head_is_read_off_its_required_checks_only_while_it_is_still_the_head(
    live_head: str, rollup: list[object], status: str
) -> None:
    host = SimpleNamespace(fetch_live_head_sha=lambda **_: live_head, fetch_required_checks_rollup=lambda **_: rollup)
    with patch("teatree.core.merge.ci_rollup.code_host_for_url", return_value=host):
        reading = live_checks_at(slug="example-owner/example-repo", head_sha=_HEAD, host_kind="github", pr_id=12)

    assert reading.status == status
