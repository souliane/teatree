"""The sweep's CI gate: the stale-base remedy gate, GitLab's head pipeline and GitHub's required checks by name."""

from dataclasses import dataclass, replace
from unittest.mock import patch

import pytest

from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.modelkit.forge_readability import ROLLUP_QUERY_FAILED
from teatree.loop.scanners.pr_sweep_ci_classify import ci_block_attempt, ci_gate_verdict
from teatree.loop.scanners.pr_sweep_types import MergeAttempt, PrSummary
from tests.teatree_backends._gitlab_wire import GitLabWire

SLUG = "souliane/teatree"
PR_ID = 5689


def _pr(*, behind_main: bool = True, is_conflicted: bool = False) -> PrSummary:
    return PrSummary(
        slug=SLUG,
        number=PR_ID,
        head_sha="a" * 40,
        is_draft=False,
        has_changes_requested=False,
        url=f"https://gitlab.example/{SLUG}/-/merge_requests/{PR_ID}",
        behind_main=behind_main,
        is_conflicted=is_conflicted,
    )


class TestCiBlockAttempt:
    @pytest.mark.parametrize(
        ("reason", "failing", "behind_main", "conflicted", "remedied"),
        [
            ("ci_red", {"test"}, True, False, True),
            ("ci_red", {"test"}, False, False, False),
            ("ci_red", {"test"}, True, True, False),
            ("ci_pending", {"test"}, True, False, False),
            ("required_checks_indeterminate", set(), True, False, False),
        ],
        ids=[
            "red-on-a-stale-base",
            "red-on-an-up-to-date-branch",
            "conflicted-needs-a-human",
            "still-running",
            "indeterminate-fails-closed",
        ],
    )
    def test_only_a_red_verdict_on_a_stale_base_is_remedied(
        self, reason: str, failing: set[str], *, behind_main: bool, conflicted: bool, remedied: bool
    ) -> None:
        remedy_calls: list[PrSummary] = []

        def remedy(pr: PrSummary) -> MergeAttempt:
            remedy_calls.append(pr)
            return MergeAttempt(
                slug=pr.slug, pr_id=pr.number, decision="needs_branch_update", reason="update_requested"
            )

        pr = _pr(behind_main=behind_main, is_conflicted=conflicted)

        attempt = ci_block_attempt(pr, reason=reason, failing=failing, remedy=remedy)

        assert remedy_calls == ([pr] if remedied else [])
        assert attempt.decision == ("needs_branch_update" if remedied else "skip")
        assert attempt.reason == ("update_requested" if remedied else reason)
        assert attempt.failing_required == tuple(sorted(failing))
        assert attempt.base_current is (not behind_main)
        assert attempt.url == pr.url


_HEAD = "a" * 40
_MR = "projects/group%2Frepo/merge_requests/1"


def _gitlab_mr() -> PrSummary:
    return PrSummary(
        slug="group/repo",
        number=1,
        head_sha=_HEAD,
        is_draft=False,
        has_changes_requested=False,
        url="https://gitlab.example/group/repo/-/merge_requests/1",
        host_kind="gitlab",
    )


def _head_pipeline(status: str) -> dict[str, object]:
    return {"status": status, "sha": _HEAD, "source": "merge_request_event"}


class TestGitlabHeadPipeline:
    @pytest.mark.parametrize(
        ("pipelines", "expected"),
        [
            ([_head_pipeline("success")], (None, set())),
            ([_head_pipeline("failed")], ("ci_red", {"pipeline"})),
            ([_head_pipeline("running")], ("ci_pending", set())),
            ([_head_pipeline("pending")], ("ci_pending", set())),
            ([_head_pipeline("canceled")], ("ci_red", {"pipeline"})),
            ([], ("ci_pending", set())),
        ],
        ids=["success", "failed", "running", "pending", "canceled", "no-pipeline"],
    )
    def test_the_head_pipeline_status_decides_the_sweep(
        self, pipelines: list[dict[str, object]], expected: tuple[str | None, set[str]]
    ) -> None:
        wire = GitLabWire({_MR: {"iid": 1, "sha": _HEAD}, f"{_MR}/pipelines": pipelines})

        with patch("teatree.backends.gitlab.client.get_client", return_value=wire):
            decision = ci_gate_verdict(_gitlab_mr())

        assert decision == expected


def _check(name: str, conclusion: str, *, started: str = "2026-11-01T10:00:00Z") -> dict[str, object]:
    status = "IN_PROGRESS" if conclusion == "" else "COMPLETED"
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "startedAt": started}


@dataclass
class _GitHubHost:
    rollup: object

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> object:
        _ = (slug, pr_id)
        return self.rollup


class TestGitHubRequiredChecks:
    @pytest.mark.parametrize(
        ("rollup", "expected"),
        [
            ([_check("test", "SUCCESS"), _check("lint", "SKIPPED")], (None, set())),
            (
                [_check("test", "FAILURE"), _check("lint", "FAILURE"), _check("docs", "SUCCESS")],
                ("ci_red", {"test", "lint"}),
            ),
            (
                [_check("test", "FAILURE"), _check("test", "SUCCESS", started="2026-11-01T11:00:00Z")],
                (None, set()),
            ),
            ([_check("test", ""), _check("lint", "SUCCESS")], ("ci_pending", set())),
            ([], ("ci_pending", set())),
            ([ROLLUP_QUERY_FAILED], ("required_checks_indeterminate", set())),
        ],
        ids=["green", "red-names-each-failing-check", "a-rerun-passed", "running", "nothing-reported", "unreadable"],
    )
    def test_the_required_checks_decide_the_sweep_and_a_red_one_names_its_checks(
        self, rollup: object, expected: tuple[str | None, set[str]]
    ) -> None:
        pull = replace(_gitlab_mr(), host_kind="github", url="https://github.com/group/repo/pull/1")

        with patch("teatree.core.merge.ci_rollup._code_host_for", return_value=_GitHubHost(rollup)):
            assert ci_gate_verdict(pull) == expected

    def test_a_pr_read_from_an_unknown_forge_is_refused_instead_of_judged(self) -> None:
        with pytest.raises(BackendResolutionError, match="not a supported forge"):
            ci_gate_verdict(replace(_gitlab_mr(), host_kind="bitbucket"))
