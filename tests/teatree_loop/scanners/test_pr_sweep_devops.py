"""The merge sweep requires a repository grant, including on the review-exempt solo path."""

from dataclasses import dataclass, field

from django.test import TestCase

from teatree.core.models.sweep_skip_streak import SWEEP_MERGE_GRANT_REQUIRED
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from teatree.loop.scanners.pr_sweep_types import BoundMergeResult
from tests._declared_repos import declaring, entry

SLUG = "acme/infrastructure"
PR_ID = 41
HEAD = "d" * 40


@dataclass(slots=True)
class _FakeApi:
    prs: list[PrSummary]
    merges: list[int] = field(default_factory=list)

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        return [pr for pr in self.prs if pr.slug == slug]

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:
        self.merges.append(pr_id)
        return BoundMergeResult(merged=True, merged_sha="e" * 40)


class _NoKeystone:
    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        raise AssertionError(clear_id)


def _sweep(api: _FakeApi) -> PrSweepScanner:
    return PrSweepScanner(
        repos=(SLUG,),
        api=api,
        keystone=_NoKeystone(),
        notifier=NullMergeNotifier(),
        solo_repos=frozenset({SLUG}),
        self_identities=("factory-bot",),
    )


def _open_pr() -> PrSummary:
    return PrSummary(
        slug=SLUG,
        number=PR_ID,
        head_sha=HEAD,
        is_draft=False,
        has_changes_requested=False,
        url=f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}",
        title="chore(infra): bump a chart",
        author="factory-bot",
        same_repo=True,
    )


class TestDevopsMergeRequestsAreNeverMerged(TestCase):
    def test_a_listed_repository_without_the_grant_is_parked(self) -> None:
        api = _FakeApi(prs=[_open_pr()])

        with declaring([entry("infra", SLUG, owner="devops")]):
            attempt = _sweep(api).evaluate_one(slug=SLUG, pr_id=PR_ID)

        assert attempt is not None
        assert (attempt.decision, attempt.reason, attempt.merged) == ("skip", SWEEP_MERGE_GRANT_REQUIRED, False)
        assert api.merges == []

    def test_an_engineering_merge_request_still_takes_the_merge_ladder(self) -> None:
        with declaring([entry("infra", SLUG)]):
            attempt = _sweep(_FakeApi(prs=[_open_pr()])).evaluate_one(slug=SLUG, pr_id=PR_ID)

        assert attempt is not None
        assert attempt.reason != SWEEP_MERGE_GRANT_REQUIRED

    def test_unlisted_repository_skip_names_the_missing_grant_and_row(self) -> None:
        api = _FakeApi(prs=[_open_pr()])
        with declaring():
            attempt = _sweep(api).evaluate_one(slug=SLUG, pr_id=PR_ID)

        assert attempt is not None
        assert attempt.decision == "skip"
        assert "merge_unattended" in attempt.reason
        assert "repos.repositories" in attempt.reason
        assert attempt.slug == SLUG
        assert api.merges == []
