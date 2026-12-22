"""Two concurrent posts on one ``(target, action)`` consume its on-behalf approval exactly once.

The on-behalf gate's single-use guarantee rides on ``OnBehalfApproval.consume`` re-reading the row under
``select_for_update`` inside ``transaction.atomic``: the second consumer waits for the first's commit, sees
``consumed_at`` stamped, and stands down instead of publishing a duplicate.
"""

import threading

import pytest

from teatree.core.models import OnBehalfApproval
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from tests.db_alias import run_racing_threads

_MR_URL = "https://gitlab.com/org/repo/-/merge_requests/385"


def _consume_from_two_threads(target: str, action: str) -> list[OnBehalfApproval | None]:
    barrier = threading.Barrier(2)

    def consume(_idx: int) -> OnBehalfApproval | None:
        barrier.wait(timeout=10)
        return OnBehalfApproval.consume(target, action)

    return run_racing_threads(consume, 2)


@pytest.mark.django_db(transaction=True)
class TestOnBehalfApprovalConcurrentConsume:
    @pytest.mark.parametrize(
        ("target", "action"),
        [
            pytest.param("org/repo!42", "post_comment", id="plain-target"),
            pytest.param(canonical_on_behalf_target(_MR_URL), "review_request_post", id="review-request-post"),
        ],
    )
    def test_two_concurrent_consumes_yield_one_winner_and_one_stand_down(self, target: str, action: str) -> None:
        OnBehalfApproval.objects.create(target=target, action=action, approver_id="souliane")

        outcomes = _consume_from_two_threads(target, action)

        winners = [outcome for outcome in outcomes if outcome is not None]
        assert len(winners) == 1, f"expected exactly one winner, got {outcomes!r}"
        assert winners[0].consumed_at is not None
        assert OnBehalfApproval.objects.filter(consumed_at__isnull=True).count() == 0
