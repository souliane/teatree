# test-path: cross-cutting — drives the sweep (loop.scanners.pr_sweep*) through the
# real merge chokepoint (core.merge, core.models.pull_request/review_verdict); no
# single src/teatree/ mirror dir covers the join.
"""The sweep's own merge must leave its ledger row reading ``merged``.

Every other sweep test stubs :meth:`PrApiClient.merge_pr_bound` outright, so
none of them can observe what the production merge path writes — the ledger row stayed
``open`` while the whole suite was green. These tests drive the sweep
through the REAL adapter (``GlabPrApiClient.merge_pr_bound`` →
``execute_bound_merge``) with only the GitLab transport stubbed, so they fail if the
recorder is removed from the merge chokepoint.

The sweep's no-CLEAR merge route is the solo-overlay bypass.
"""

from dataclasses import dataclass, field, replace
from unittest.mock import patch

import pytest

from teatree.core.merge.execution import merge_ticket_pr
from teatree.core.models import AutoReviewDispatch, ImplementedIssueMarker, PullRequest, Ticket
from teatree.core.models.merge_clear import ClearRequest, MergeClear
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher, NullMergeNotifier
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.loop.scanners.pr_sweep_ports import MergeKeystone, PrApiClient
from teatree.loop.scanners.pr_sweep_types import BoundMergeResult
from tests._declared_repos import declare, entry
from tests._dispatched_verdicts import dispatched_review_task
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

SLUG = "souliane/teatree"
PR_ID = 53
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}"
ISSUE_URL = "https://gitlab.com/souliane/teatree/-/issues/3984"
HEAD = "feedfacecafebabe1234567890abcdef12345678"
MERGED_SHA = "abcdef1234567890abcdef1234567890abcdef12"


@pytest.fixture(autouse=True)
def _non_substrate_diff():
    with patch(
        "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths",
        return_value=["src/teatree/loop/scanners/pr_sweep.py"],
    ):
        yield


@pytest.fixture(autouse=True)
def _repo_internal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def _merge_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.backends.gitlab.client.GitLabCodeHost.current_user", lambda self: "souliane")


@pytest.fixture(autouse=True)
def _declared_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("teatree", SLUG)])


def _forge(*, closes_the_issue: bool = False) -> GitLabApiStub:
    closed_by = {int(ISSUE_URL.rsplit("/", 1)[1]): PR_ID} if closes_the_issue else {}
    return GitLabApiStub(
        sha=HEAD,
        merge_sha=MERGED_SHA,
        author="durations-refresh[bot]",
        note_author="souliane",
        same_repo=True,
        web_url=f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}" if closes_the_issue else "",
        closed_by=closed_by,
        closing_repo=SLUG,
    )


def _open_pr() -> PrSummary:
    return PrSummary(
        slug=SLUG,
        number=PR_ID,
        head_sha=HEAD,
        is_draft=False,
        has_changes_requested=False,
        url=PR_URL,
        title=f"PR {PR_ID}",
        behind_main=False,
        author="souliane",
        same_repo=None,
    )


@dataclass(slots=True)
class _SweepApi:
    """The production merge adapter, with only the two read calls scripted.

    ``merge_pr_bound`` is delegated VERBATIM to :class:`GlabPrApiClient`, which is
    what makes this an end-to-end exercise of the sweep's merge path rather than a
    restatement of a stub's return value.
    """

    prs: tuple[PrSummary, ...]
    merge_calls: list[tuple[str, int, str]] = field(default_factory=list)

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        return [pr for pr in self.prs if pr.slug == slug]

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:
        self.merge_calls.append((slug, pr_id, expected_head_oid))
        return GlabPrApiClient().merge_pr_bound(slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid)


@dataclass(slots=True)
class _RefusingKeystone:
    """A keystone that refuses every CLEAR, so only the no-CLEAR route can merge."""

    calls: list[int] = field(default_factory=list)

    def merge_clear(self, *, clear_id: int, human_authorized: str = "") -> tuple[bool, str, str, str, str]:
        self.calls.append(clear_id)
        return False, "", "keystone_refused", "", ""


def _seed_ledger() -> tuple[Ticket, PullRequest]:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, issue_url=ISSUE_URL)
    waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
    record_merge_prerequisites_for_test(ticket, HEAD)
    row = PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=PR_URL,
        repo=SLUG,
        iid=str(PR_ID),
    )
    assert row.state == PullRequest.State.OPEN
    return ticket, row


def _record_cold_review() -> None:
    ReviewVerdict.record(
        pr_id=PR_ID,
        slug=SLUG,
        reviewed_sha=HEAD,
        verdict="merge_safe",
        reviewer_identity="cold-reviewer",
        task=dispatched_review_task(slug=SLUG, pr_id=PR_ID, sha=HEAD),
    )


def _sweep(api: PrApiClient, keystone: MergeKeystone, forge: GitLabApiStub | None = None) -> list[str]:
    scanner = PrSweepScanner(
        repos=(SLUG,),
        api=api,
        keystone=keystone,
        notifier=NullMergeNotifier(),
        overlay="t3-teatree",
        solo_overlay=True,
        self_identities=("souliane",),
    )
    with patch_gitlab(forge or _forge()):
        return [signal.kind for signal in scanner.scan()]


class TestTicketlessBotMerge:
    def test_same_repo_bot_without_a_verdict_queues_cold_review(self) -> None:
        api = _SweepApi(prs=(replace(_open_pr(), author="durations-refresh[bot]", same_repo=True),))
        scanner = PrSweepScanner(
            repos=(SLUG,),
            api=api,
            keystone=_RefusingKeystone(),
            notifier=NullMergeNotifier(),
            overlay="t3-teatree",
            solo_overlay=True,
            self_identities=("souliane",),
            auto_review_dispatch=True,
            review_dispatcher=AutoReviewTaskDispatcher(),
        )

        with patch_gitlab(_forge()):
            signals = scanner.scan()

        assert [signal.kind for signal in signals] == ["pr_sweep.flag_no_review"]
        assert signals[0].payload["review_dispatched"] is True
        assert AutoReviewDispatch.objects.filter(slug=SLUG, pr_id=PR_ID, head_sha=HEAD).exists()
        assert PullRequest.objects.owning_ticket(slug=SLUG, pr_id=PR_ID) is None

    def test_same_repo_bot_merges_through_sweep_without_creating_an_owner(self) -> None:
        _record_cold_review()
        api = _SweepApi(prs=(replace(_open_pr(), author="durations-refresh[bot]", same_repo=True),))

        kinds = _sweep(api, _RefusingKeystone())

        assert kinds == ["pr_sweep.merged"]
        assert api.merge_calls == [(SLUG, PR_ID, HEAD)]
        assert not Ticket.objects.exclude(role=Ticket.Role.REVIEWER).exists()
        assert not PullRequest.objects.exists()

    def test_ticketless_clear_merges_through_keystone_without_creating_an_owner(self) -> None:
        _record_cold_review()
        clear = MergeClear.issue(
            ClearRequest(
                pr_id=PR_ID,
                slug=SLUG,
                reviewed_sha=HEAD,
                reviewer_identity="cold-reviewer",
                gh_verify_result="green",
                blast_class="logic",
                host_kind="gitlab",
            )
        )

        with patch_gitlab(_forge()):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert outcome.merged_sha == MERGED_SHA
        assert outcome.ticket_state == ""
        assert not Ticket.objects.exclude(role=Ticket.Role.REVIEWER).exists()
        assert not PullRequest.objects.exists()


class TestSoloOverlayBypassRecordsTheMerge:
    def test_sweep_merged_pr_leaves_its_ledger_row_merged(self) -> None:
        _, row = _seed_ledger()
        _record_cold_review()
        api = _SweepApi(prs=(_open_pr(),))

        kinds = _sweep(api, _RefusingKeystone())

        assert kinds == ["pr_sweep.merged"]
        assert api.merge_calls == [(SLUG, PR_ID, HEAD)]
        row.refresh_from_db()
        assert row.state == PullRequest.State.MERGED

    def test_the_merge_time_record_frees_the_budget_slot_for_a_sweep_merged_pr(self) -> None:
        """The post hook completes the marker at merge time: intake releases with no operator action."""
        _seed_ledger()
        _record_cold_review()
        marker = ImplementedIssueMarker.objects.create(issue_url=ISSUE_URL, overlay="t3-teatree")
        assert marker.state != ImplementedIssueMarker.State.COMPLETED

        _sweep(_SweepApi(prs=(_open_pr(),)), _RefusingKeystone(), _forge(closes_the_issue=True))

        marker.refresh_from_db()
        assert marker.state == ImplementedIssueMarker.State.COMPLETED
