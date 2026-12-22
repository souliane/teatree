"""A publish body that REPORTS failure rolls the on-behalf consume + audit back.

The publish bodies signal failure by returning ``(message, 1)`` rather than
raising — the GitLab POST returning a falsy body is exactly that shape. Only a
raise used to roll the enclosing ``transaction.atomic`` back, so a returned
failure committed the single-use approval's consume and wrote an audit for a post
that never landed: the operator's approval was burned and the ledger lied.
"""

import pytest
from django.test import TestCase

from teatree.cli.review.default_draft import publish_live_post
from teatree.cli.review.on_behalf import publish_or_blocked, publish_or_blocked_issue
from teatree.cli.review.service import ReviewService
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.models import LivePostApproval, OnBehalfApproval, OnBehalfAudit
from tests._merge_request_detail import is_merge_request_detail, open_merge_request
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import OWNED_REPO, seed_away_posture, seed_forbidding_posture

_APPROVER = "human-operator"
_REVIEW_TARGET = f"{OWNED_REPO}!7"


class TestReturnedFailureRollsBackTheApproval(TestCase):
    @pytest.fixture(autouse=True)
    def _blocking_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        seed_forbidding_posture()

    def test_a_failed_post_leaves_the_approval_unconsumed_and_writes_no_audit(self) -> None:
        OnBehalfApproval.record("acme/alpha!7", "post_comment", _APPROVER)

        message, code = publish_or_blocked("acme/alpha", 7, "post_comment", lambda: ("Failed to post comment", 1))

        assert (message, code) == ("Failed to post comment", 1)
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1
        assert OnBehalfAudit.objects.count() == 0

    def test_a_successful_post_still_consumes_the_approval_and_audits(self) -> None:
        OnBehalfApproval.record("acme/alpha!7", "post_comment", _APPROVER)

        message, code = publish_or_blocked("acme/alpha", 7, "post_comment", lambda: ("OK note_id=1", 0))

        assert (message, code) == ("OK note_id=1", 0)
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=False).count() == 1
        assert OnBehalfAudit.objects.count() == 1

    def test_the_issue_scoped_twin_rolls_back_identically(self) -> None:
        OnBehalfApproval.record("acme/alpha#7", "post_issue_comment", _APPROVER)

        message, code = publish_or_blocked_issue(
            "acme/alpha", 7, "post_issue_comment", lambda: ("Failed to post comment", 1)
        )

        assert (message, code) == ("Failed to post comment", 1)
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 1
        assert OnBehalfAudit.objects.count() == 0


class _FailingPostAPI:
    """A GitLab API whose comment POST returns an empty body — the reported-failure shape."""

    def __init__(self) -> None:
        self.posts = 0

    def current_username(self) -> str:
        return "reviewer"

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        return []

    def post_json(self, endpoint: str, payload: object) -> dict[str, object]:
        self.posts += 1
        return {}

    def get_json(self, endpoint: str) -> object:
        if is_merge_request_detail(endpoint):
            return open_merge_request()
        if endpoint.endswith("/approvals"):
            return {"approved_by": []}
        return []


class TestTheRecordedAuthorizationSurvivesAFailedPost(TestCase):
    @pytest.fixture(autouse=True)
    def _blocking_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        seed_forbidding_posture()
        allow_forge_repos(f"gitlab:{OWNED_REPO}")

    def test_a_failed_live_post_leaves_the_approval_unconsumed(self) -> None:
        consent = OnBehalfApproval.record(_REVIEW_TARGET, "post_comment", _APPROVER)
        LivePostApproval.record(mr_url=_REVIEW_TARGET, slack_ts="1700000000.0001", slack_user_id="U-OPERATOR")
        api = _FailingPostAPI()
        service = ReviewService(token="t", api=api)

        outcome = service.post_comment(OWNED_REPO, 7, "lgtm", live=True)

        assert outcome == ("Failed to post comment", 1)
        assert api.posts == 1
        consent.refresh_from_db()
        assert consent.consumed_at is None
        assert LivePostApproval.objects.filter(consumed_at__isnull=True).count() == 1


class TestTheLiveTokenSurvivesAFailedPostWhenThePresetAllowsTheAction(TestCase):
    @pytest.fixture(autouse=True)
    def _allow_live_post(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        seed_away_posture(COLLEAGUE_PR_REVIEW)
        allow_forge_repos(f"gitlab:{OWNED_REPO}")

    def test_a_failed_live_post_leaves_the_approval_unconsumed(self) -> None:
        LivePostApproval.record(mr_url=_REVIEW_TARGET, slack_ts="1700000000.0001", slack_user_id="U-OPERATOR")
        api = _FailingPostAPI()
        service = ReviewService(token="t", api=api)

        outcome = service.post_comment(OWNED_REPO, 7, "lgtm", live=True)

        assert outcome == ("Failed to post comment", 1)
        assert api.posts == 1
        assert LivePostApproval.objects.filter(consumed_at__isnull=True).count() == 1


class _TransportDiedError(RuntimeError):
    """A publish body that blows up mid-post rather than reporting a failure tuple."""


class TestTheLivePostConsumeIsScopedToALandedPost(TestCase):
    def test_a_landed_post_consumes_the_token(self) -> None:
        LivePostApproval.record(mr_url="org/repo!7", slack_ts="1700000000.0001", slack_user_id="U-OPERATOR")

        result = publish_live_post(repo="org/repo", mr=7, publish=lambda: ("OK note_id=1", 0))

        assert result == ("OK note_id=1", 0)
        assert LivePostApproval.objects.filter(consumed_at__isnull=False).count() == 1

    def test_a_raising_post_leaves_the_token_unconsumed(self) -> None:
        LivePostApproval.record(mr_url="org/repo!7", slack_ts="1700000000.0001", slack_user_id="U-OPERATOR")

        def boom() -> tuple[str, int]:
            raise _TransportDiedError

        with pytest.raises(_TransportDiedError):
            publish_live_post(repo="org/repo", mr=7, publish=boom)

        assert LivePostApproval.objects.filter(consumed_at__isnull=True).count() == 1

    def test_a_missing_token_refuses_without_running_the_publish(self) -> None:
        ran: list[str] = []

        def post() -> tuple[str, int]:
            ran.append("posted")
            return "OK note_id=1", 0

        message, code = publish_live_post(repo="org/repo", mr=7, publish=post)

        assert code == 1
        assert "live post blocked" in message
        assert ran == []
