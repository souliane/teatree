"""A polled panel must not re-enter itself, and a morphed card must keep its identity.

The board polls every 4s and morphs the result over itself. When a
render takes longer than that, polls overlap, the column tree re-morphs continuously
and a click lands on an element mid-replacement: the card does not open.

Both halves are markup contracts, so both are asserted here rather than in a browser:
``hx-sync`` is what stops a poll overlapping itself, and a stable ``id`` is what lets
idiomorph morph a card in place instead of replacing the node under the cursor.
"""

# test-path: cross-cutting — scans every polled dash page for the poll contract, seeding core models

import re

from django.urls import reverse

from teatree.core.models.ticket import Ticket
from tests.factories import TicketFactory
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

_POLLING_ELEMENT = re.compile(r"<[^>]*hx-trigger=\"every [^\"]+\"[^>]*>", re.DOTALL)
_POLLED_PAGES = ("dash:board", "dash:board_lifecycle", "dash:live", "dash:health", "dash:loops", "dash:settings")


class PollsCannotOverlapTestCase(TestCase):
    def _polling_elements(self) -> list[tuple[str, str]]:
        return [
            (name, match.group(0))
            for name in _POLLED_PAGES
            for match in _POLLING_ELEMENT.finditer(self.client.get(reverse(name)).content.decode())
        ]

    def test_there_is_at_least_one_polling_element_to_check(self) -> None:
        assert self._polling_elements(), 'the scan found no `hx-trigger="every …"` element — it cannot prove anything'

    def test_every_polling_element_serialises_its_own_requests(self) -> None:
        offenders = [where for where, element in self._polling_elements() if "hx-sync=" not in element]
        assert not offenders, (
            "these polled elements can start a request while their previous one is still "
            "in flight, so a slow page re-morphs under the cursor — add `hx-sync`: " + ", ".join(offenders)
        )


class MorphedCardsKeepTheirIdentityTestCase(TestCase):
    def test_every_board_card_carries_a_stable_id(self) -> None:
        tickets = [TicketFactory(state=Ticket.State.WORK_STARTED) for _ in range(3)]
        body = self.client.get(reverse("dash:board_lifecycle")).content.decode()
        for ticket in tickets:
            assert f'id="card-{ticket.pk}"' in body, f"card for ticket {ticket.pk} has no stable id to morph onto"
