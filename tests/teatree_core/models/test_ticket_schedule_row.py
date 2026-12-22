"""A loop's schedule row stays not_started: the FSM opens neither rung out of it."""

from django.test import TestCase
from django_fsm import can_proceed

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.models import PlanArtifact, Ticket
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests.factories import loop_schedule_row, ticket_at

_FORGE_ISSUE = "https://gitlab.com/team/repo/-/issues/9"


def _planned(issue_url: str) -> Ticket:
    ticket = ticket_at(issue_url)
    PlanArtifact.objects.create(ticket=ticket, plan_text="legacy plan", recorded_by="planner")
    return ticket


class TestTheFsmRefusesAScheduleRow(TestCase):
    def test_scope_is_closed_on_every_registered_schedule_row(self) -> None:
        for scheme in LoopAnchorScheme:
            with self.subTest(scheme=scheme):
                assert not can_proceed(loop_schedule_row(scheme).scope)

    def test_code_direct_is_closed_on_every_registered_schedule_row_carrying_a_legacy_plan(self) -> None:
        for scheme in LoopAnchorScheme:
            with self.subTest(scheme=scheme):
                assert not can_proceed(_planned(scheme.url("t3-teatree")).code_direct)

    def test_code_direct_is_closed_on_an_unfiled_owner_message_row_carrying_a_plan(self) -> None:
        assert not can_proceed(_planned(f"{SYNTHETIC_LOOP_UMBRELLA_URL}#owner-message=97").code_direct)

    def test_a_forge_ticket_keeps_both_rungs(self) -> None:
        ticket = _planned(_FORGE_ISSUE)

        assert can_proceed(ticket.scope)
        assert can_proceed(ticket.code_direct)
