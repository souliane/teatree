"""Concurrent ``_claim_or_reclaim`` grants the durable review-request claim once.

Under a clean live scan, two callers racing the claim on the same canonical MR URL must yield exactly one ``post`` and
one ``suppress`` over exactly one row: a recent concurrent claim is not a stale orphan and must not be reclaimed, or
two duplicate review requests would go out.
"""

import threading

import pytest

from teatree.core.gates.review_request_guard import GuardTarget, _claim_or_reclaim, canonical_mr_url
from teatree.core.models import ReviewRequestPost
from tests.db_alias import run_racing_threads

_MR_URL = "https://gitlab.com/org/repo/-/merge_requests/385"
_TARGET = GuardTarget(channel_id="C0DEMOCHAN1", channel_name="review-channel", token="xoxb-bot")


@pytest.mark.django_db(transaction=True)
class TestReviewRequestClaimConcurrent:
    def test_concurrent_claims_grant_one_post(self) -> None:
        canonical = canonical_mr_url(_MR_URL)
        barrier = threading.Barrier(2)

        def claim(_idx: int) -> str:
            barrier.wait(timeout=10)
            return _claim_or_reclaim(canonical, _TARGET, "overlay-a").action

        outcomes = run_racing_threads(claim, 2)

        assert sorted(outcomes) == ["post", "suppress"], outcomes
        assert ReviewRequestPost.objects.filter(mr_url=canonical).count() == 1
