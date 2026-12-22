"""A halted e2e whose test login was refused waits for an admin: nothing signs in again, nothing is debugged."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase

from teatree.agent_sandbox.e2e_login import E2E_LOGIN_ENTRY
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal
from teatree.started_tickets.recovery import RECOVERY_KEY, TEST_LOGIN
from tests._e2e_suite_kit import LEGACY_USER, suite_forge
from tests.teatree_started_tickets.test_started_tickets import _failed, _outcome_of, _pending, _started

_STORED = "teatree.agent_sandbox.e2e_login_refusal.pass_or_default"
_REFUSED = "test_login_refused: test login refused: the test site refused the test login, so no spec ran"


def _later(ticket: Ticket):
    ticket.refresh_from_db()
    after = dt.datetime.fromisoformat(ticket.extra[RECOVERY_KEY][TEST_LOGIN]["after"])
    with patch("django.utils.timezone.now", return_value=after + dt.timedelta(days=2)):
        return _outcome_of(ticket)


class TestARefusedTestLoginWaitsForAnAdmin(TestCase):
    def setUp(self) -> None:
        self.forge = self.enterContext(suite_forge())
        self.enterContext(patch(_STORED, return_value="dummy-refused-value"))

    def test_no_debugging_or_retry_task_is_scheduled_before_or_after_the_cooldown(self) -> None:
        ticket = _started(390, state=Ticket.State.TESTED)
        _failed(ticket, "e2e", hours_ago=0, error=_REFUSED)
        _failed(ticket, "e2e", hours_ago=0, error=_REFUSED)

        first = _outcome_of(ticket)
        second = _later(ticket)

        ticket.refresh_from_db()
        assert "waiting" in first.action, first.action
        assert "waiting" in second.action, second.action
        assert _pending(ticket) == []
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert not ticket.extra[RECOVERY_KEY][TEST_LOGIN].get("parked")
        assert not E2eLoginRefusal.objects.exists()
        [card] = DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        assert E2E_LOGIN_ENTRY in str(card.evidence)
        assert self.forge.asked == []

    def test_once_a_new_value_is_stored_the_halted_phase_runs_again(self) -> None:
        ticket = _started(391, state=Ticket.State.TESTED)
        _failed(ticket, "e2e", hours_ago=0, error=_REFUSED)
        E2eLoginRefusal.objects.refuse(
            entry=E2E_LOGIN_ENTRY,
            customer="acme",
            account=LEGACY_USER,
            value_fingerprint=fingerprint("dummy-refused-value"),
            ticket_pk=ticket.pk,
        )
        with patch(_STORED, return_value="dummy-refused-value"):
            waiting = _outcome_of(ticket)

        with patch(_STORED, return_value="dummy-new-value"):
            settled = _later(ticket)

        ticket.refresh_from_db()
        assert "waiting" in waiting.action, waiting.action
        assert settled.action.startswith("retrying"), settled.action
        assert len(_pending(ticket)) == 1
        assert not ticket.tasks.filter(phase="debugging").exists()
        assert TEST_LOGIN not in ticket.extra.get(RECOVERY_KEY, {})
        assert E2eLoginRefusal.objects.get().cleared_at is not None
