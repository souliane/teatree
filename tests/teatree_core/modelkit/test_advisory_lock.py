import threading

import pytest
from django.db import connection, transaction
from django.db.transaction import TransactionManagementError
from django.test import TransactionTestCase

from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from tests.db_alias import run_racing_threads

LOCK_WAIT_SECONDS = 10.0
POLLS_FOR_THE_RIVAL = 200
POLL_SECONDS = 0.05


def _waiting_advisory_locks() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
        return cursor.fetchone()[0]


class TestAdvisoryTransactionLock(TransactionTestCase):
    def test_the_lock_needs_an_open_transaction(self) -> None:
        with pytest.raises(TransactionManagementError, match="lasts as long as a transaction"):
            advisory_transaction_lock("registry")

    def test_a_rival_for_the_same_name_waits_until_the_holder_commits(self) -> None:
        holding, release, order = threading.Event(), threading.Event(), []

        def holder() -> None:
            with transaction.atomic():
                advisory_transaction_lock("registry")
                holding.set()
                release.wait(LOCK_WAIT_SECONDS)
                order.append("holder commits")

        def rival() -> None:
            holding.wait(LOCK_WAIT_SECONDS)
            with transaction.atomic():
                advisory_transaction_lock("registry")
                order.append("rival holds")

        def release_once_the_rival_waits() -> None:
            pause = threading.Event()
            for _ in range(POLLS_FOR_THE_RIVAL):
                if _waiting_advisory_locks():
                    break
                pause.wait(POLL_SECONDS)
            release.set()

        workers = (holder, rival, release_once_the_rival_waits)
        run_racing_threads(lambda idx: workers[idx](), len(workers), timeout=LOCK_WAIT_SECONDS + 5)

        assert order == ["holder commits", "rival holds"]

    def test_a_rival_for_another_name_does_not_wait(self) -> None:
        holding, rival_done = threading.Event(), threading.Event()

        def holder() -> None:
            with transaction.atomic():
                advisory_transaction_lock("registry")
                holding.set()
                assert rival_done.wait(LOCK_WAIT_SECONDS)

        def rival() -> None:
            holding.wait(LOCK_WAIT_SECONDS)
            with transaction.atomic():
                advisory_transaction_lock("another registry")
            rival_done.set()

        workers = (holder, rival)
        run_racing_threads(lambda idx: workers[idx](), len(workers), timeout=LOCK_WAIT_SECONDS + 5)

        assert rival_done.is_set()
