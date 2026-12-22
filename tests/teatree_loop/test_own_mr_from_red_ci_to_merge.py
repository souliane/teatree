# test-path: cross-cutting — one own merge request through the fix-round persistence (loop.persistence), SHIP's
# triage into the review-request command (colleague_review, core.management) and the sweep's merge chokepoint
# (loop.scanners.pr_sweep, core.merge); no single src/teatree/ mirror dir covers the join.
"""With intake paused, our open merge request goes from a red required job to its merge, asked for review once.

Only the forge, the Slack transport, the review channel and the worker's repair are replaced; the own-MR pipeline
classifier, the loop's dispatch, the start gate, the fix-round persistence, the review-request command and the merge
chokepoint run for real.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import PullRequest, ReviewRequestPost, ReviewVerdict, Task, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.ticket_start_record import StartSource, approve_start
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.dispatch import dispatch
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.loop.scanners.own_mr_ci_facts import GitLabRedPipelineReader
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import NullMergeNotifier
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import declaring, entry
from tests._dispatched_verdicts import dispatched_review_task
from tests._fake_gitlab_merge_request import approved_by_a_listed_colleague
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests._merge_chain_fixtures import planned_ticket
from tests._owner_aliases import register_owner_aliases
from tests._send_gate import allow_slack_channels
from tests.factories import clean_review_at, waive_rubric
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture
from tests.teatree_core.conftest import record_merge_prerequisites_for_test
from tests.teatree_core.models.test_own_open_merge_request_runs_with_starts_paused import _starts_paused
from tests.teatree_core.models.test_ticket_start_record import ADMIN, _persist
from tests.teatree_loop.scanners.test_own_mr_ci_facts import _MERGE_REQUEST
from tests.teatree_loop.scanners.test_own_mr_ci_facts import _Client as _PipelineClient
from tests.teatree_loop.scanners.test_review_request_send import (
    _CHANNEL,
    _HEAD,
    _NEW_HEAD,
    _SLUG,
    _URL,
    _Forge,
    _mr,
    _ship_triage_pass,
    _Slack,
    _world,
)
from tests.teatree_loop.test_pr_sweep_records_merged_row import _RefusingKeystone, _SweepApi

pytestmark = pytest.mark.real_start_gate

_ISSUE = "https://gitlab.example.com/group/repo/-/issues/42"
_LANE = "cold-reviewer"


def _listed(sha: str, *, status: str) -> dict[str, object]:
    pr = _mr(sha=sha)
    pr["head_pipeline"] = {"status": status, "sha": sha}
    return pr


class _RedPipeline(_PipelineClient):
    """The forge's pipeline of our merge request at its head: the required ``backend-tests`` job failed."""

    def __init__(self) -> None:
        super().__init__(
            **{
                _MERGE_REQUEST: {
                    "state": "opened",
                    "draft": False,
                    "sha": _HEAD,
                    "target_branch": "main",
                    "head_pipeline": {"id": 4711, "sha": _HEAD},
                }
            }
        )

    @staticmethod
    def resolve_project(repo_path: str) -> SimpleNamespace | None:
        return SimpleNamespace(project_id=42, default_branch="main") if repo_path == _SLUG else None


def _scanned(forge: _Forge) -> list[ScanSignal]:
    """The own-MR scanner as the SHIP domain wires it: its red-pipeline reader reads the forge's failed jobs."""
    with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=_RedPipeline()):
        return MyPrsScanner(host=forge, red_facts_reader=GitLabRedPipelineReader()).scan()


def _repairs_scheduled(signals: list[ScanSignal], forge: _Forge) -> list[Task]:
    """The loop's own dispatch and persistence of *signals*: the repair rounds they schedule."""
    with patch(
        "teatree.loop.fix_dispatch._live_head",
        side_effect=lambda url: forge.fetch_live_head_sha(slug=_SLUG, pr_id=int(url.rsplit("/", 1)[1])),
    ):
        return [task for action in dispatch(signals) for task in _persist(action)]


class TestOurMergeRequestFromARedJobToItsMerge(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _starts_paused()
        self.enterContext(
            patch.object(get_overlay(FACTORY_OVERLAY), "first_review_requests", DefaultOverlay.first_review_requests)
        )
        seed_permitting_posture()
        self.enterContext(declaring([entry("repo", _SLUG)]))
        allow_slack_channels(_CHANNEL)
        register_owner_aliases("alice")
        self.forge = _Forge(user="alice", my_prs=[_listed(_HEAD, status="failed")])
        self.slack = _Slack()
        self.ticket = planned_ticket(Ticket.State.PR_OPENED)
        Ticket.objects.filter(pk=self.ticket.pk).update(issue_url=_ISSUE)
        approve_start(self.ticket, by=ADMIN, source=StartSource.CARD)
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=_URL, repo=_SLUG, iid="7")
        ReviewVerdict.record(
            pr_id=7, slug=_SLUG, reviewed_sha=_HEAD, verdict="hold", reviewer_identity=_LANE, ticket=self.ticket
        )

    def _tick(self) -> None:
        with _world(self.slack, self.forge):
            _ship_triage_pass(self.forge, self.slack)

    def _posts(self) -> list[str]:
        return [text for _channel, text, _ts in self.slack.posts if _URL in text]

    def _merge(self, head: str = _NEW_HEAD) -> list[str]:
        listed = PrSummary(
            slug=_SLUG,
            number=7,
            head_sha=head,
            is_draft=False,
            has_changes_requested=False,
            url=_URL,
            title="fix: thing 7",
            behind_main=False,
            author="alice",
            same_repo=None,
        )
        sweep = PrSweepScanner(
            repos=(_SLUG,),
            api=_SweepApi(prs=(listed,)),
            keystone=_RefusingKeystone(),
            notifier=NullMergeNotifier(),
            overlay="t3-teatree",
            solo_overlay=True,
            self_identities=("alice",),
        )
        forge = GitLabApiStub(sha=head, merge_sha="b" * 40, same_repo=True, changed_paths=("app/export.py",))
        with (
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=["app/export.py"]),
            patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
            patch("teatree.backends.gitlab.client.GitLabCodeHost.current_user", return_value="alice"),
            patch.object(
                GitLabMergeRequest, "for_url", return_value=approved_by_a_listed_colleague(_URL, head, owner="alice")
            ),
            patch_gitlab(forge),
        ):
            return [signal.kind for signal in sweep.scan()]

    def _repair_lands(self, fix: Task) -> None:
        """The fake worker: its repair round completes and its push is the merge request's new head."""
        fix.claim(claimed_by="worker")
        fix.complete()
        self.forge.my_prs = [_mr(sha=_NEW_HEAD)]

    def test_a_red_job_a_fix_a_fresh_verdict_one_review_request_and_the_merge(self) -> None:
        [fix] = _repairs_scheduled(_scanned(self.forge), self.forge)
        self._tick()
        assert (fix.ticket_id, fix.phase, self._posts()) == (self.ticket.pk, "debugging", [])
        assert "9001 backend-tests" in fix.execution_reason

        self._repair_lands(fix)
        self._tick()
        assert self._posts() == []
        assert AutoReviewDispatch.objects.filter(slug=_SLUG, pr_id=7, head_sha=_NEW_HEAD).count() == 1

        reviewed = clean_review_at(_URL, _NEW_HEAD)
        reviewed.task = dispatched_review_task(slug=_SLUG, pr_id=7, sha=_NEW_HEAD)
        reviewed.save(update_fields=["task"])
        self._tick()
        self._tick()
        assert len(self._posts()) == 1
        assert ReviewRequestPost.objects.filter(mr_url=_URL).count() == 1

        waive_rubric(self.ticket)
        record_merge_prerequisites_for_test(self.ticket, _NEW_HEAD)
        self.ticket.record_anti_vacuity_attestation(_NEW_HEAD, "the export retry is covered", [], no_new_tests=True)
        assert self._merge() == ["pr_sweep.merged"]
        assert PullRequest.objects.get(url=_URL).state == PullRequest.State.MERGED

    def test_a_green_listing_repairs_nothing_and_its_held_head_is_neither_asked_for_nor_merged(self) -> None:
        self.forge.my_prs = [_listed(_HEAD, status="success")]

        repairs = _repairs_scheduled(_scanned(self.forge), self.forge)
        self._tick()
        self._tick()

        assert repairs == []
        assert not Task.objects.filter(ticket=self.ticket, phase="debugging").exists()
        assert self._posts() == []
        waive_rubric(self.ticket)
        record_merge_prerequisites_for_test(self.ticket, _HEAD)
        assert "pr_sweep.merged" not in self._merge(_HEAD)
        assert PullRequest.objects.get(url=_URL).state == PullRequest.State.OPEN
