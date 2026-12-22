from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.gates.fix_dod_gate import FixRecordDodError
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.fix_record_types import FIX_RECORD_FIELDS

_RECORD = {
    "root_cause": "the FixRecord check ran only after the merge",
    "evidence": "mark_delivered was the only reader of fix_record_dod",
    "regression_test": "tests/teatree_core/test_fix_record_ship_gate.py::TestAFixTicketShipsOnlyWithItsFixRecord",
    "recurrence_fingerprint": "ticket_scheduling.refuse_unless_shippable:fix_record_dod",
}
_REQUIRED = FIX_RECORD_FIELDS
_RETURN_NOTICE = "do not report the run failed for it"


def _ticket(kind: str = Ticket.Kind.FIX, *, record: dict[str, str] | None = None, override: str = "") -> Ticket:
    ticket = Ticket.objects.create(
        overlay="example", role=Ticket.Role.AUTHOR, kind=kind, state=Ticket.State.SELF_REVIEWED
    )
    if record is not None:
        ticket.record_fix_record(record)
    if override:
        ticket.record_fix_record_override(override)
    return ticket


def _shipping_task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="shipping")
    return Task.objects.create(ticket=ticket, session=session, phase="shipping")


def _brief(ticket: Ticket) -> str:
    task = _shipping_task(ticket)
    return "\n".join(phase_specific_lines(task, []))


class TestAFixTicketShipsOnlyWithItsFixRecord(TestCase):
    def assert_ships(self, ticket: Ticket) -> None:
        ticket.ship()
        ticket.save()
        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.PR_OPENED

    def test_a_fix_ticket_with_no_record_is_refused_by_ship_and_stays_self_reviewed(self) -> None:
        ticket = _ticket()

        with pytest.raises(FixRecordDodError, match="fix_record"):
            ticket.ship()

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.SELF_REVIEWED

    def test_a_complete_record_an_override_or_a_feature_ticket_ships(self) -> None:
        shippable = {
            "complete record": _ticket(record=_RECORD),
            "override": _ticket(override="the fix is a one-line doc correction"),
            "feature ticket": _ticket(Ticket.Kind.FEATURE),
        }
        for name, ticket in shippable.items():
            with self.subTest(name):
                self.assert_ships(ticket)


class TestAMergeThatSkipsShipStillMeetsTheDeliveryCheck(TestCase):
    def test_a_fix_ticket_with_no_record_is_refused_delivery(self) -> None:
        ticket = _ticket()
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.RETRO_RECORDED)
        ticket.refresh_from_db()

        with pytest.raises(FixRecordDodError, match="fix_record"):
            ticket.mark_delivered()


class TestTheShippingBriefAsksForTheMissingFixRecord(TestCase):
    def test_a_fix_ticket_with_no_record_is_told_to_return_it(self) -> None:
        brief = _brief(_ticket())
        assert '"fix_record"' in brief
        assert all(field in brief for field in _REQUIRED)
        assert _RETURN_NOTICE in brief
        assert "record-red" not in brief
        assert "observed_red" not in brief

    def test_a_partial_record_still_lists_every_field(self) -> None:
        brief = _brief(_ticket(record={"root_cause": "the check ran too late"}))

        assert all(field in brief for field in _REQUIRED)

    def test_a_complete_record_an_override_or_a_feature_ticket_is_told_nothing(self) -> None:
        silent = {
            "complete record": _ticket(record=_RECORD),
            "override": _ticket(override="the fix is a one-line doc correction"),
            "feature ticket": _ticket(Ticket.Kind.FEATURE),
        }
        for name, ticket in silent.items():
            with self.subTest(name):
                brief = _brief(ticket)
                assert "fix_record" not in brief
                assert _RETURN_NOTICE not in brief


class TestTheShippingRunThatReturnsTheRecordShipsInTheSameRun(TestCase):
    def setUp(self) -> None:
        # The pre-open self-review gate is its own concern; here it is answered as satisfied, as core's tests do.
        owed = patch("teatree.core.models.self_review.SelfReview.owed_before_open", return_value="")
        owed.start()
        self.addCleanup(owed.stop)

    def claimed_shipping_task(self, ticket: Ticket) -> Task:
        task = _shipping_task(ticket)
        for phase in ("testing", "reviewing", "retro"):
            task.session.visit_phase(phase)
        task.claim(claimed_by="loop-slot")
        return task

    def test_the_recorded_envelope_satisfies_the_ship_the_completion_runs(self) -> None:
        ticket = _ticket()
        task = self.claimed_shipping_task(ticket)

        record_result_envelope(
            task,
            {"summary": "opened the PR", "commands_executed": ["t3 teatree pr create"], "fix_record": _RECORD},
            phase="shipping",
        )

        ticket.refresh_from_db()
        assert ticket.extra["fix_record"]["root_cause"] == _RECORD["root_cause"]
        assert ticket.state == Ticket.State.PR_OPENED
