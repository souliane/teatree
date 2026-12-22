"""Concurrent answers to one chat message stamp ``answered_at`` exactly once.

``agent_answered_question`` is one conditional UPDATE, so the ``answered_at IS NULL`` guard is evaluated inside the
statement and a second concurrent stamper matches no row. A read-then-write implementation lets every racer observe
NULL and stamp: each would report one transitioned row.
"""

import threading

import pytest

from teatree.core.models import PendingChatInjection
from tests.db_alias import run_racing_threads

SLACK_TS = "1700000000.000100"
STAMPERS = 4


@pytest.mark.django_db(transaction=True)
class TestAnsweredAtStampConcurrency:
    def test_exactly_one_of_many_concurrent_answers_transitions_the_row(self) -> None:
        PendingChatInjection.record(channel="D1", slack_ts=SLACK_TS, text="what is the plan?")
        everyone_ready = threading.Barrier(STAMPERS, timeout=10)

        def answer(_worker: int) -> int:
            everyone_ready.wait()
            return PendingChatInjection.agent_answered_question(SLACK_TS)

        transitioned = run_racing_threads(answer, STAMPERS)

        assert sorted(transitioned) == [0] * (STAMPERS - 1) + [1]
        assert PendingChatInjection.objects.get(slack_ts=SLACK_TS).answered_at is not None
