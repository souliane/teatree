import datetime as dt
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from teatree.core.backend_protocols import DraftState, PrOpenState
from teatree.core.gates.review_request_guard import GuardTarget, ReconcileResult, ReconcileStatus
from teatree.core.models import ReviewRequestPost
from teatree.loop.scanners.review_nag import ReviewNagScanner
from teatree.loop.scanners.review_nag_claim import ReviewNagPostReconciliationError

pytestmark = pytest.mark.django_db

_OVERLAY = "an-overlay-nobody-registered"


def naggable_host() -> MagicMock:
    host = MagicMock()
    host.get_pr_author.return_value = "the-owner"
    host.get_pr_open_state.return_value = PrOpenState.OPEN
    host.fetch_pr_draft_state.return_value = DraftState.NOT_DRAFT
    host.get_mr_approvals.return_value = {
        "approvals_left": 1,
        "approved_by": [],
        "unresolved_resolvable": 0,
        "count": 0,
    }
    host.list_pr_review_activity.return_value = []
    return host


def quiet_thread() -> MagicMock:
    messaging = MagicMock()
    messaging.fetch_thread_replies.return_value = []
    messaging.fetch_message.return_value = {"reactions": []}
    return messaging


class TestReviewNagReplyTimestamp:
    def test_reply_timestamp_save_failure_is_reported_and_keeps_the_claim_to_prevent_a_second_post(
        self,
    ) -> None:
        guard = "teatree.core.gates.review_request_guard"
        post = ReviewRequestPost.objects.create(
            mr_url="https://gitlab.example/x/-/merge_requests/1",
            overlay=_OVERLAY,
            slack_channel_id="C1",
            slack_thread_ts="ts.1",
            created_at=timezone.now() - dt.timedelta(days=3),
        )
        scanner = ReviewNagScanner(
            messaging=quiet_thread(), host=naggable_host(), identities=("the-owner",), overlay_name=_OVERLAY
        )
        with (
            patch(
                f"{guard}.resolve_guard_target", return_value=GuardTarget(channel_id="C1", channel_name="r", token="")
            ),
            patch(f"{guard}.reconcile_out_of_band", return_value=ReconcileResult(ReconcileStatus.ABSENT)),
            patch("teatree.loop.scanners.review_nag.OnBehalfSlackEgress") as egress,
            patch("teatree.loop.scanners.review_nag.reask_group_mention", return_value="<!subteam^S0CORE>"),
        ):
            egress.return_value.post.return_value = {"ok": True, "ts": ""}

            with pytest.raises(ReviewNagPostReconciliationError, match="timestamp"):
                scanner.scan()
            assert scanner.scan() == []

            assert egress.return_value.post.call_count == 1
        post.refresh_from_db()
        assert post.last_nag_at is not None
        assert post.nag_count == 1
