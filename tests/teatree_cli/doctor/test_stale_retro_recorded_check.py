"""RETRO_RECORDED is neither settled nor progressing — a stall there is silent.

``_SETTLED_STATES`` deliberately excludes RETRO_RECORDED (a MERGED PR is not yet
DELIVERED), but nothing else watches a ticket parked there when the retro worker
fails or never dispatches. The check is advisory, matching
``check_dead_ticket_rows``'s posture.
"""

import io
from collections.abc import Callable
from contextlib import redirect_stdout
from datetime import timedelta
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from teatree.cli.doctor.checks_stale_retro_recorded import check_stale_retro_recorded
from teatree.core.models import Session, Task, Ticket, TicketTransition


def _echoes(check: Callable[[], bool]) -> tuple[bool, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        ok = check()
    return ok, buf.getvalue()


def _retro_recorded_ticket(*, days: int) -> Ticket:
    ticket = Ticket.objects.create(
        issue_url=f"https://github.com/souliane/teatree/issues/{1000 + days}",
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.RETRO_RECORDED,
    )
    session = Session.objects.create(ticket=ticket, overlay=ticket.overlay, agent_id="retrospecting")
    task = Task.objects.create(ticket=ticket, session=session, phase="retrospecting", subject="retrospect")
    Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - timedelta(days=days))
    return ticket


class TestStaleRetroRecordedIsNamed(TestCase):
    """A ticket aged past the grace window in RETRO_RECORDED is surfaced with a remedy."""

    def test_an_aged_ticket_is_surfaced(self) -> None:
        ticket = _retro_recorded_ticket(days=9)

        ok, out = _echoes(check_stale_retro_recorded)

        assert ok, "the check gated the run on a decision only an operator can make"
        assert "WARN" in out
        assert str(ticket.pk) in out

    def test_a_ticket_younger_than_the_grace_window_is_left_alone(self) -> None:
        """A retro dispatched minutes ago has not failed yet — reporting it is noise."""
        _retro_recorded_ticket(days=0)

        _ok, out = _echoes(check_stale_retro_recorded)

        assert out == "", f"a freshly-dispatched retro was reported as stale: {out!r}"

    def test_none_aged_is_silent(self) -> None:
        """The control: with no RETRO_RECORDED ticket at all, the check says nothing."""
        Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.DELIVERED)

        _ok, out = _echoes(check_stale_retro_recorded)

        assert out == "", f"a settled ticket was reported as a stale retro: {out!r}"

    def test_a_delivered_ticket_is_not_reported(self) -> None:
        """Once mark_delivered() fires, the ticket is off the walked state entirely."""
        ticket = _retro_recorded_ticket(days=9)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.DELIVERED)

        _ok, out = _echoes(check_stale_retro_recorded)

        assert out == "", f"a delivered ticket was reported as stale: {out!r}"

    def test_a_fresh_retro_transition_does_not_inherit_the_age_of_an_old_task(self) -> None:
        ticket = _retro_recorded_ticket(days=9)
        TicketTransition.objects.create(ticket=ticket, from_state=Ticket.State.MERGED, to_state=ticket.state)

        ok, out = _echoes(check_stale_retro_recorded)

        assert ok
        assert out == ""

    def test_unrelated_new_work_cannot_hide_a_stalled_retro(self) -> None:
        ticket = _retro_recorded_ticket(days=9)
        Task.objects.create(ticket=ticket, session=ticket.sessions.get(), phase="coding", subject="Different work")

        ok, out = _echoes(check_stale_retro_recorded)

        assert ok
        assert f"{ticket.pk}." in out

    def test_the_ten_oldest_stalls_are_named_even_when_they_were_inserted_last(self) -> None:
        tickets = [_retro_recorded_ticket(days=days) for days in range(3, 15)]

        ok, out = _echoes(check_stale_retro_recorded)

        assert ok
        assert ", ".join(str(ticket.pk) for ticket in reversed(tickets[2:])) in out
        assert "and 2 more" in out

    def test_missing_age_evidence_is_reported_as_unverified(self) -> None:
        ticket = Ticket.objects.create(state=Ticket.State.RETRO_RECORDED)

        ok, out = _echoes(check_stale_retro_recorded)

        assert not ok
        assert "UNVERIFIED" in out and str(ticket.pk) in out
        assert "past the retro" not in out

    def test_an_unreadable_ticket_table_fails_the_probe(self) -> None:
        with patch.object(Ticket.objects, "filter", side_effect=OperationalError("read failed")):
            ok, out = _echoes(check_stale_retro_recorded)

        assert not ok
        assert "UNVERIFIED" in out
