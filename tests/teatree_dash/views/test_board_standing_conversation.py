# test-path: cross-cutting — the dash board read through its URL against core's Ticket and the standing-conversation anchor.
"""The lifecycle board lists tickets only: the standing coordinator conversation row is never a card or a count."""

import re

from django.urls import reverse

from teatree.core.models.ticket import Ticket
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.factories import SessionFactory, TaskFactory, TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

State = Ticket.State
_NOT_STARTED_COUNT = re.compile(
    r'id="col-not-started">(?:<span[^>]*></span>)?Not started<span class="badge[^"]*">(\d+)<'
)


def _standing_row() -> Ticket:
    anchor = standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="@factory")
    row = TicketFactory(
        issue_url=anchor,
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        state=State.NOT_STARTED,
        short_description="Slack conversations (coordinating)",
    )
    TaskFactory(ticket=row, session=SessionFactory(ticket=row), phase="coordinating")
    return row


class TestTheStandingConversationIsNotOnTheLifecycleBoard(TestCase):
    def _bodies(self, params: dict[str, str] | None = None) -> list[str]:
        return [
            self.client.get(reverse(route), params or {}).content.decode()
            for route in ("dash:board_lifecycle", "dash:board_columns")
        ]

    def test_with_only_the_conversation_row_the_board_shows_no_card_and_a_count_of_zero(self) -> None:
        row = _standing_row()

        for params in ({}, {"ignored": "1"}):
            for body in self._bodies(params):
                assert f'data-ticket="{row.pk}"' not in body
                assert "data-ticket=" not in body
                assert "Slack conversations (coordinating)" not in body
                assert _NOT_STARTED_COUNT.search(body).group(1) == "0"

    def test_a_real_author_ticket_still_shows_beside_the_conversation_row(self) -> None:
        row = _standing_row()
        ticket = TicketFactory(state=State.NOT_STARTED, role=Ticket.Role.AUTHOR, short_description="a real ticket")

        for body in self._bodies():
            assert f'data-ticket="{ticket.pk}"' in body
            assert f'data-ticket="{row.pk}"' not in body
            assert _NOT_STARTED_COUNT.search(body).group(1) == "1"

    def test_the_row_and_its_task_are_left_as_they_were(self) -> None:
        row = _standing_row()

        self._bodies()

        row.refresh_from_db()
        assert row.state == State.NOT_STARTED
        assert row.tasks.count() == 1

    def test_a_focus_link_to_the_conversation_row_shows_nothing(self) -> None:
        row = _standing_row()

        body = self.client.get(reverse("dash:board_lifecycle"), {"focus": row.pk}).content.decode()

        assert "data-ticket=" not in body
