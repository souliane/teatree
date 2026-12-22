"""Concurrent ``BotPing.claim_delivery`` grants the DM to exactly one tick.

``notify_user``'s double-DM was a bare ``filter → first → delete`` guard that two concurrent ticks both passed. The
claim is one ``select_for_update`` re-read inside ``transaction.atomic``, so only one tick wins the right to deliver;
this pins that single grant under real two-thread contention.
"""

import threading

import pytest

from teatree.core.models import BotPing, DeliveryClaim
from tests.db_alias import run_racing_threads

_KEY = "concurrent-claim-key"


def _claim_from_two_threads() -> list[int | DeliveryClaim]:
    barrier = threading.Barrier(2)

    def claim(_idx: int) -> int | DeliveryClaim:
        barrier.wait(timeout=10)
        return BotPing.claim_delivery(_KEY, kind="info", text="tests are green")

    return run_racing_threads(claim, 2)


@pytest.mark.django_db(transaction=True)
class TestClaimDeliveryConcurrent:
    def test_clean_slate_grants_exactly_one_winner(self) -> None:
        outcomes = _claim_from_two_threads()

        [winner] = [claim for claim in outcomes if isinstance(claim, int)]
        assert winner == BotPing.objects.get(idempotency_key=_KEY).pk
        assert DeliveryClaim.IN_FLIGHT in outcomes
        assert list(BotPing.objects.filter(idempotency_key=_KEY).values_list("status", flat=True)) == [
            BotPing.Status.SENDING
        ]

    def test_recoverable_prior_row_grants_exactly_one_winner(self) -> None:
        BotPing.objects.create(
            idempotency_key=_KEY,
            kind=BotPing.Kind.INFO.value,
            status=BotPing.Status.FAILED,
            text="first attempt failed",
        )

        outcomes = _claim_from_two_threads()

        [winner] = [claim for claim in outcomes if isinstance(claim, int)]
        assert winner == BotPing.objects.get(idempotency_key=_KEY).pk
        assert DeliveryClaim.IN_FLIGHT in outcomes
        assert BotPing.objects.filter(idempotency_key=_KEY).count() == 1

    def test_already_sent_row_never_grants_redelivery(self) -> None:
        BotPing.objects.create(
            idempotency_key=_KEY,
            kind=BotPing.Kind.INFO.value,
            status=BotPing.Status.SENT,
            text="already delivered",
            posted_ts="1700000000.000100",
        )

        outcomes = _claim_from_two_threads()

        assert outcomes == [DeliveryClaim.ALREADY_SENT, DeliveryClaim.ALREADY_SENT]
