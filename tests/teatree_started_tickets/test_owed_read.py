"""A recovery action that cannot advance the ticket yields intake after its second pass."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets.intake import assess
from tests.teatree_started_tickets.test_started_tickets import _outcome_of, _pending, _started


class TestTheRecoveryActionCannotHoldIntakeIndefinitely(TestCase):
    def test_an_error_during_dispatch_spends_a_retry_and_runs_after_the_wait(self) -> None:
        ticket = _started(937)
        with patch.object(sweep_module, "_dispatch", side_effect=RuntimeError("checkout metadata unavailable")):
            assert assess(ticket.overlay, 2).holds
            _outcome_of(ticket)
            assert assess(ticket.overlay, 2).holds
            _outcome_of(ticket)
            assert not assess(ticket.overlay, 2).holds
            ticket.refresh_from_db()
            wait = ticket.active_wait()
            assert wait
            assert "checkout metadata unavailable" in wait["reason"]
        after = dt.datetime.fromisoformat(wait["until"])
        with patch.object(timezone, "now", return_value=after):
            _outcome_of(ticket)
        assert [task.phase for task in _pending(ticket)] == ["planning"]
