"""The GitHub half of ``t3 review run``: a pull request audits into the same payload a GitLab merge request does.

The host is stood in at the URL's host seam, so no forge is reached; repositories and people are invented.
"""

import json
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from teatree.backends.github import GitHubCodeHost
from teatree.cli.review import review_app
from teatree.cli.review import run_github as github
from teatree.core.backend_protocols import ApprovalState, PrOpenState
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

URL = "https://github.com/example-owner/example-repo/pull/12"


class StubHost(GitHubCodeHost):
    def __init__(self, *, open_state: PrOpenState = PrOpenState.OPEN, failure: Exception | None = None) -> None:
        super().__init__(token="example-token")
        self.open_state, self.failure = open_state, failure

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return self.open_state

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        if self.failure is not None:
            raise self.failure
        return [
            {"filename": "src/example.py", "additions": 5, "deletions": 2},
            {"filename": "tests/test_example.py", "additions": 8, "deletions": 0},
        ]

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=0, approved_by=[], unresolved_resolvable=1)

    def list_pr_reviews(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return [
            {"user": {"login": "example-reviewer"}, "state": "APPROVED"},
            {"user": {"login": "example-author"}, "state": "PENDING"},
            {"user": {"login": "example-changer"}, "state": "APPROVED"},
            {"user": {"login": "example-changer"}, "state": "CHANGES_REQUESTED"},
        ]


def _audit(host: object) -> tuple[int, RawAPIDict]:
    with patch.object(github, "code_host_for_url", return_value=host):
        result = CliRunner().invoke(review_app, ["run", URL])
    return result.exit_code, json.loads(result.output.strip())


def test_a_pull_request_audits_into_the_merge_request_shape() -> None:
    code, payload = _audit(StubHost())

    assert code == 0
    assert (payload["mr"], payload["forge"], payload["url"]) == ("example-owner/example-repo!12", "github", URL)
    assert payload["changes"] == {"files": 2, "additions": 13, "deletions": 2}
    assert payload["existing_review"] == {
        "open_discussions": 1,
        "draft_notes": 1,
        "approvals": 1,
        "approved_by": ["example-reviewer"],
    }
    assert payload["verdict"] == "needs_attention"
    assert payload["findings_catalog"] == [
        "1 unpublished draft note of ours already on it — publish or delete them before posting again"
    ]


@pytest.mark.parametrize(
    ("state", "verdict"), [(PrOpenState.MERGED, "skipped_merged"), (PrOpenState.CLOSED, "skipped_closed")]
)
def test_a_merged_or_closed_pull_request_is_skipped(state: PrOpenState, verdict: str) -> None:
    assert _audit(StubHost(open_state=state))[1]["verdict"] == verdict


@pytest.mark.parametrize(
    "host",
    [None, StubHost(open_state=PrOpenState.UNKNOWN), StubHost(failure=CommandFailedError(["GET"], 1, "", "gone"))],
    ids=["no-read-token", "live-state-unknown", "read-refused"],
)
def test_a_pull_request_that_cannot_be_read_is_unavailable_never_ready(host: object) -> None:
    code, payload = _audit(host)

    assert (code, payload["error"]) == (1, "api_unavailable")
