"""Cards for different tickets are never duplicates, and a card the sweep withdrew is asked again once."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.intake import ticket_start_approval
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.owner_dm_sweep import run_sweep

pytestmark = pytest.mark.real_start_gate


def _start_cards(count: int) -> list[Ticket]:
    tickets = [
        Ticket.objects.create(overlay="teatree", repos=["app"], short_description="Self-improve: a loop keeps failing")
        for _ in range(count)
    ]
    with patch.object(ticket_start_approval, "free_start_seats", return_value=count):
        for ticket in tickets:
            ticket_start_approval.start_or_ask(ticket, intent="investigate")
    return tickets


def _rows(ticket: Ticket) -> list[DeferredQuestion]:
    return list(
        DeferredQuestion.objects.filter(
            dedupe_marker__startswith=f"{ticket_start_approval.MARKER}{ticket.pk}:"
        ).order_by("pk")
    )


class TestStartCardsSurviveTheSweep(TestCase):
    def test_three_start_cards_for_three_tickets_are_not_duplicates(self) -> None:
        tickets = _start_cards(3)

        assert run_sweep().resolved == 0
        assert all(row.is_pending for ticket in tickets for row in _rows(ticket))


class TestAWithdrawnCardIsAskedAgain(TestCase):
    def test_a_card_the_sweep_withdrew_is_raised_again_once(self) -> None:
        [ticket] = _start_cards(1)
        [first] = _rows(ticket)
        first.mark_stale("duplicate of an older thread that is still open", resolver_id="dm_sweep")

        ticket_start_approval.start_or_ask(ticket, intent="investigate")
        ticket_start_approval.start_or_ask(ticket, intent="investigate")

        rows = _rows(ticket)
        assert len(rows) == 2
        assert [row.is_pending for row in rows] == [False, True]

    def test_a_card_an_admin_dismissed_is_not_raised_again(self) -> None:
        [ticket] = _start_cards(1)
        [first] = _rows(ticket)
        DeferredQuestion.consume(first.pk, dismissed_reason="not needed")

        ticket_start_approval.start_or_ask(ticket, intent="investigate")

        assert len(_rows(ticket)) == 1
