"""The GitHub sweep arm reads each open pull request through the repository's own host; a missing head is loud."""

from dataclasses import dataclass, field
from unittest.mock import patch

import pytest

from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, ApprovalState
from teatree.core.modelkit.forge_merge_state import MergeConflictState, PrMergeState
from teatree.core.review.pr_next_action import APPROVED, AWAITING_APPROVAL, UNKNOWN
from teatree.loop.scanners.pr_sweep_github import GitHubPrApiClient
from teatree.types import RawAPIDict, ScannerError

SLUG = "example-owner/example-repo"
HEAD = "d" * 40


@dataclass(slots=True)
class _Host:
    head: str = HEAD
    conflict: MergeConflictState = MergeConflictState.CLEAN
    review: ApprovalState = field(
        default_factory=lambda: ApprovalState(
            approvals_left=1, approved_by=[], unresolved_resolvable=0, count=0, changes_requested=False
        )
    )
    asked: list[str] = field(default_factory=list)

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]:
        self.asked.append(f"{repo} {state} {author}".strip())
        return [
            {
                "number": 12,
                "html_url": f"https://github.com/{SLUG}/pull/12",
                "title": "feat: a change",
                "user": {"login": "example-person"},
                "draft": False,
                "created_at": "2026-12-01T10:00:00Z",
                "updated_at": "2026-12-02T10:00:00Z",
            }
        ]

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self.head

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        return PrMergeState(state="OPEN", merge_commit_oid="", conflict=self.conflict)

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        return True

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return self.review


def _listed(host: _Host | None) -> list:
    with (
        patch("teatree.loop.scanners.pr_sweep_github.code_host_for_url", return_value=host),
        patch("teatree.loop.scanners.pr_sweep_github.owns_forge_item", return_value=True),
    ):
        return GitHubPrApiClient("example").list_open_prs(slug=SLUG)


def test_an_open_pull_request_carries_its_number_head_author_conflict_and_forge() -> None:
    host = _Host(conflict=MergeConflictState.CONFLICTED)

    (summary,) = _listed(host)

    assert (summary.number, summary.head_sha, summary.author, summary.host_kind) == (
        12,
        HEAD,
        "example-person",
        "github",
    )
    assert (summary.url, summary.is_conflicted, summary.same_repo) == (f"https://github.com/{SLUG}/pull/12", True, True)
    assert host.asked == [f"{SLUG} open"]


@pytest.mark.parametrize(
    ("review", "approvals", "count", "changes_requested"),
    [
        ({"approvals_left": 0, "count": 1, "changes_requested": False}, APPROVED, 1, False),
        ({"approvals_left": 1, "count": 1, "changes_requested": False}, AWAITING_APPROVAL, 1, False),
        ({"approvals_left": 1, "count": 0, "changes_requested": True}, AWAITING_APPROVAL, 0, True),
        ({"approvals_left": 1}, UNKNOWN, None, True),
    ],
    ids=["approved", "awaiting-another-approval", "changes-requested", "decision-unread-holds"],
)
def test_the_summary_carries_github_s_review_decision_and_an_unread_one_holds_the_merge(
    review: dict[str, object], approvals: str, count: int | None, *, changes_requested: bool
) -> None:
    host = _Host(review=ApprovalState(**{"approved_by": [], "unresolved_resolvable": 0, **review}))

    (summary,) = _listed(host)

    assert (summary.approvals, summary.approval_count, summary.has_changes_requested) == (
        approvals,
        count,
        changes_requested,
    )


@pytest.mark.parametrize(
    ("host", "detail"),
    [(None, "no GitHub login can read"), (_Host(head=HEAD_SHA_UNREADABLE), "could not be read")],
)
def test_no_login_or_an_unreadable_head_is_a_scanner_error_never_an_empty_pass(host: _Host | None, detail: str) -> None:
    with pytest.raises(ScannerError, match=detail):
        _listed(host)


def test_no_write_route_updates_a_github_branch_so_the_sweep_only_flags_it() -> None:
    assert GitHubPrApiClient().update_pr_branch(slug=SLUG, pr_id=12, expected_head_oid=HEAD) is False
