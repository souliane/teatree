"""`t3 ticket dod-override` only asks: it raises the owner's waiver card per head and records no override itself."""

from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import DeferredQuestion, Ticket

_HEAD = "a" * 40


class TicketDodOverrideTest(TestCase):
    def test_asks_the_owner_per_head_and_records_no_override(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/1")
        with patch("teatree.core.management.commands.ticket.e2e_bypass_heads", return_value=(_HEAD,)):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "dod-override", str(ticket.pk), "--reason", "non-UI config change"),
            )
        ticket.refresh_from_db()
        assert "dod_e2e_override" not in (ticket.extra or {})
        assert result["heads"] == [_HEAD]
        cards = cast("list[int]", result["cards"])
        assert len(cards) == 1
        assert DeferredQuestion.objects.get(pk=cards[0]).is_pending

    def test_no_head_to_bind_to_exits_nonzero_and_asks_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/3")
        with (
            patch("teatree.core.management.commands.ticket.e2e_bypass_heads", return_value=()),
            pytest.raises(SystemExit),
        ):
            call_command("ticket", "dod-override", str(ticket.pk), "--reason", "x")
        assert not DeferredQuestion.objects.exists()

    def test_blank_reason_exits_nonzero_and_records_nothing(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/2")
        with pytest.raises(SystemExit):
            call_command("ticket", "dod-override", str(ticket.pk), "--reason", "   ")
        ticket.refresh_from_db()
        assert "dod_e2e_override" not in (ticket.extra or {})

    def test_unknown_ticket_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit):
            call_command("ticket", "dod-override", "999999", "--reason", "x")
