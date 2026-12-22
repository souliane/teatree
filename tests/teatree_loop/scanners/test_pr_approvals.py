"""Tests for ``PrApprovalScanner`` — revives the M7 merge_authorization lane.

Anti-vacuity: the scanner emits an approval signal on a real forge-approval
payload (RED if the lane stays cold), and the twin — a not-yet-approved PR —
emits nothing.
"""

import datetime as dt
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import ApprovalState
from teatree.core.models import ModeOverride
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_assignment import ReviewAssignment
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.ticket import Ticket
from teatree.loop.domain_jobs import single_overlay_messaging_jobs
from teatree.loop.incoming_event_handling import recheck_approval_checks
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.pr_approvals import PrApprovalScanner, sync_forge_approvals
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import posture_permits_cm
from tests.teatree_loop.test_incoming_event_handling_gitlab import (
    CHANNEL,
    IIDS,
    PROJECT,
    TS,
    URLS,
    FakeForge,
    FakeSlack,
    _users,
)


class _ApprovedHost:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        self.calls.append((repo, pr_iid))
        return ApprovalState(approvals_left=0, approved_by=["colleague"], unresolved_resolvable=0)


class _UnapprovedHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0, count=0, required=1)


class _FailedClosedHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0)


class _NobodyApprovedHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=0, approved_by=[], unresolved_resolvable=0, count=0, required=0)


class _CountOnlyApprovedHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return ApprovalState(approvals_left=0, approved_by=[], unresolved_resolvable=0, count=1)


class _RaisingHost:
    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        msg = "forge is down"
        raise RuntimeError(msg)


def _raise_slack_down(**_kwargs: object) -> None:
    msg = "slack is down"
    raise RuntimeError(msg)


class _PrApprovalScannerTestBase(TestCase):
    def _review_requested_pr(self, *, repo: str = "o/r", iid: str = "7") -> PullRequest:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/70")
        pr = PullRequest.objects.create(
            ticket=ticket,
            overlay="teatree",
            url=f"https://gitlab.com/{repo}/-/merge_requests/{iid}",
            repo=repo,
            iid=iid,
        )
        pr.request_review()
        pr.save()
        return pr


class TestPrApprovalScannerEmitsSignal(_PrApprovalScannerTestBase):
    def test_forge_approved_pr_emits_pr_approved_signal(self) -> None:
        pr = self._review_requested_pr()

        with posture_permits_cm():
            signals = PrApprovalScanner(overlay="teatree", host=_ApprovedHost()).scan()

        assert [s.kind for s in signals] == ["pr.approved"]
        assert signals[0].payload["url"] == pr.url
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.APPROVED

    def test_unapproved_pr_emits_nothing(self) -> None:
        pr = self._review_requested_pr()

        signals = PrApprovalScanner(overlay="teatree", host=_UnapprovedHost()).scan()

        assert signals == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED

    def test_no_review_requested_rows_is_a_noop(self) -> None:
        assert PrApprovalScanner(overlay="teatree", host=_ApprovedHost()).scan() == []


class TestApprovalEffectsFollowTheCommittedState(_PrApprovalScannerTestBase):
    """The approval effects publish only once ``APPROVED`` is committed.

    ``approve()`` is an in-memory FSM transition; the row is not ``APPROVED``
    until the caller's ``save()`` commits, so the review ledger is closed only then.
    """

    def test_no_approval_effects_when_the_state_save_fails(self) -> None:
        pr = self._review_requested_pr()

        def _boom(*_args: object, **_kwargs: object) -> None:
            msg = "disk I/O error"
            raise DatabaseError(msg)

        with (
            posture_permits_cm(),
            patch.object(ReviewAssignment, "approve_for_mr") as closed,
            patch.object(PullRequest, "save", _boom),
            self.captureOnCommitCallbacks(execute=True),
        ):
            approved = sync_forge_approvals(_ApprovedHost(), [pr])

        assert approved == []
        closed.assert_not_called()
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED


class TestSyncForgeApprovals(_PrApprovalScannerTestBase):
    """#8: the pure per-row sync helper — the first production writer of APPROVED."""

    def test_forge_approved_pr_transitions_to_approved(self) -> None:
        pr = self._review_requested_pr()
        host = _ApprovedHost()

        with posture_permits_cm():
            approved = sync_forge_approvals(host, [pr])

        assert [row.pk for row in approved] == [pr.pk]
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.APPROVED
        assert host.calls == [("o/r", 7)]

    def test_no_approvals_left_with_nobody_approving_is_not_approved(self) -> None:
        pr = self._review_requested_pr()

        assert sync_forge_approvals(_NobodyApprovedHost(), [pr]) == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED

    def test_an_approving_review_count_is_an_approval_when_the_forge_lists_no_names(self) -> None:
        pr = self._review_requested_pr()

        with posture_permits_cm():
            assert sync_forge_approvals(_CountOnlyApprovedHost(), [pr]) == [pr]

    def test_an_approved_row_whose_approval_was_lost_goes_back_to_review_requested(self) -> None:
        pr = self._review_requested_pr()
        pr.approve()
        pr.save()

        PrApprovalScanner(overlay="teatree", host=_UnapprovedHost()).scan()

        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED

    def test_an_approval_read_that_failed_closed_keeps_the_row_approved(self) -> None:
        pr = self._review_requested_pr()
        pr.approve()
        pr.save()

        PrApprovalScanner(overlay="teatree", host=_FailedClosedHost()).scan()

        pr.refresh_from_db()
        assert pr.state == PullRequest.State.APPROVED

    def test_an_approved_row_still_approved_stays_approved_and_is_not_announced_again(self) -> None:
        pr = self._review_requested_pr()
        pr.approve()
        pr.save()

        assert PrApprovalScanner(overlay="teatree", host=_ApprovedHost()).scan() == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.APPROVED

    def test_unapproved_pr_stays_review_requested(self) -> None:
        pr = self._review_requested_pr()

        assert sync_forge_approvals(_UnapprovedHost(), [pr]) == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED

    def test_non_review_requested_rows_are_skipped(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/71")
        open_pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://gitlab.com/o/r/-/merge_requests/12", repo="o/r", iid="12"
        )
        host = _ApprovedHost()

        assert sync_forge_approvals(host, [open_pr]) == []
        assert host.calls == []  # never polled — not in REVIEW_REQUESTED

    def test_open_pr_with_a_posted_request_takes_it_and_its_approval(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/72")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://gitlab.com/o/r/-/merge_requests/13", repo="o/r", iid="13"
        )
        posted_at = timezone.now() - dt.timedelta(hours=8)
        ReviewRequestPost.objects.create(
            mr_url=pr.url,
            overlay="teatree",
            slack_channel_id="C1",
            slack_thread_ts="1794375000.000100",
            created_at=posted_at,
        )

        with posture_permits_cm():
            signals = PrApprovalScanner(overlay="teatree", host=_ApprovedHost()).scan()

        assert [s.payload["url"] for s in signals] == [pr.url]
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.APPROVED
        assert pr.review_requested_at == posted_at
        assert pr.slack_url == "https://slack.com/archives/C1/p1794375000000100"

    def test_open_pr_with_only_an_unposted_claim_stays_open(self) -> None:
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/73")
        pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url="https://gitlab.com/o/r/-/merge_requests/14", repo="o/r", iid="14"
        )
        ReviewRequestPost.objects.create(mr_url=pr.url, overlay="teatree", slack_channel_id="C1", slack_thread_ts="")
        host = _ApprovedHost()

        assert PrApprovalScanner(overlay="teatree", host=host).scan() == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.OPEN
        assert host.calls == []

    def test_forge_error_isolated_per_row(self) -> None:
        pr = self._review_requested_pr()

        assert sync_forge_approvals(_RaisingHost(), [pr]) == []
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.REVIEW_REQUESTED


class TestTheCheckFollowsTheApprovalSync(TestCase):
    """No event and no channel history: the approval sync alone brings the check in line, also under afk."""

    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("afk", reason="the preset this test exercises")
        allow_slack_channels(CHANNEL)
        self.slack = FakeSlack(message={"type": "message", "user": "U0OWNER", "ts": TS, "text": f"review {URLS[0]}"})
        self.forge = FakeForge(approved={URLS[0]: True})
        scanner = SlackBroadcastsScanner(
            backend=self.slack, channels=[CHANNEL], fetch_channel_history=self.slack.history, classify_mrs=self.forge
        )
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[scanner]))
        ticket = Ticket.objects.create(overlay="teatree", issue_url="https://x/71")
        self.pr = PullRequest.objects.create(
            ticket=ticket, overlay="teatree", url=URLS[0], repo=PROJECT, iid=str(IIDS[0])
        )
        self.pr.request_review()
        self.pr.save()
        record_review_request_post(
            mr_url=URLS[0], slack_channel_id=CHANNEL, slack_thread_ts=TS, overlay="teatree"
        ).mark_posted_here()

    @staticmethod
    def scanner(host: object) -> PrApprovalScanner:
        return PrApprovalScanner(overlay="teatree", host=host, recheck_checks=recheck_approval_checks)  # type: ignore[arg-type]

    def test_an_approval_advances_the_pr_without_checking_the_owners_unmerged_post(self) -> None:
        forge_shows(*URLS, approved=True)
        self.scanner(_ApprovedHost()).scan()
        self.pr.refresh_from_db()
        assert self.pr.state == PullRequest.State.APPROVED
        assert _users(self.slack.message, "white_check_mark") == []

        self.forge.approved[URLS[0]] = False
        self.scanner(_UnapprovedHost()).scan()

        assert _users(self.slack.message, "white_check_mark") == []
        self.pr.refresh_from_db()
        assert self.pr.state == PullRequest.State.REVIEW_REQUESTED

    def test_a_message_that_cannot_be_read_never_undoes_the_approval(self) -> None:
        self.slack.fetch_message = _raise_slack_down  # type: ignore[method-assign]

        signals = self.scanner(_ApprovedHost()).scan()

        assert [signal.kind for signal in signals] == ["pr.approved"]

    def test_the_loop_builds_the_scanner_with_the_re_read_the_event_handler_runs(self) -> None:
        scanners = [job.scanner for job in single_overlay_messaging_jobs(self.slack)]

        assert [s.recheck_checks for s in scanners if isinstance(s, PrApprovalScanner)] == [recheck_approval_checks]
