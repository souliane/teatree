import threading
from unittest.mock import patch

from django.test import TransactionTestCase

from teatree.core.modelkit import db_retry
from tests._row_lock import lock_timeout_of, release_row_after


class ControlDbUnderContention(TransactionTestCase):
    """Committed rows, a connection that gives up on a lock quickly, and a retry back-off short enough to test."""

    LOCK_TIMEOUT_MS = 200
    HOLD_SECONDS = 1.0

    def setUp(self) -> None:
        self.enterContext(lock_timeout_of(self.LOCK_TIMEOUT_MS))
        self.enterContext(patch.object(db_retry, "_FIRST_DELAY", 0.05))
        self.enterContext(patch.object(db_retry, "_MAX_DELAY", 0.1))

    def _hold_the_row_for_a_while(self, table: str, pk: object) -> threading.Timer:
        holder = release_row_after(table, pk, seconds=self.HOLD_SECONDS)
        self.addCleanup(holder.join)
        return holder
