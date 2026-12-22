"""The dream umbrella row is made from the setting, hosts gaps, and is never offered for work or closed."""

import pytest
from django.test import TestCase

from teatree.core.intake.ticket_start_approval import MARKER, never_start, sweep
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.dream_umbrella import ensure_umbrella_ticket, umbrella_ticket

pytestmark = pytest.mark.real_start_gate

ISSUES_URL = "https://gitlab.com/o/factory/-/issues/476"
WORK_ITEMS_URL = "https://gitlab.com/o/factory/-/work_items/476"


class TestEnsureUmbrellaTicket(TestCase):
    def test_a_blank_setting_makes_no_row(self) -> None:
        assert ensure_umbrella_ticket("") is None
        assert Ticket.objects.count() == 0

    def test_makes_the_row_ignored(self) -> None:
        umbrella = ensure_umbrella_ticket(WORK_ITEMS_URL)

        assert umbrella is not None
        assert (umbrella.issue_url, umbrella.state) == (WORK_ITEMS_URL, Ticket.State.IGNORED)

    def test_another_spelling_of_the_issue_finds_the_same_row(self) -> None:
        first = ensure_umbrella_ticket(ISSUES_URL)

        second = ensure_umbrella_ticket(WORK_ITEMS_URL)

        assert first is not None
        assert second is not None
        assert second.pk == first.pk
        assert umbrella_ticket(WORK_ITEMS_URL) == first
        assert Ticket.objects.count() == 1

    def test_a_row_someone_already_works_keeps_its_state(self) -> None:
        worked = Ticket.objects.create(issue_url=ISSUES_URL, state=Ticket.State.WORK_STARTED)

        ensure_umbrella_ticket(ISSUES_URL)

        worked.refresh_from_db()
        assert worked.state == Ticket.State.WORK_STARTED

    def test_the_start_sweep_neither_asks_for_it_nor_marks_its_issue_for_closing(self) -> None:
        umbrella = ensure_umbrella_ticket(WORK_ITEMS_URL)

        assert sweep() == 0

        assert umbrella is not None
        umbrella.refresh_from_db()
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER).exists()
        assert never_start(umbrella) is None
