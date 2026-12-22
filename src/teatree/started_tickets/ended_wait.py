"""A wait a person dated has ended: the next phase starts only for an open issue the factory's standing yes covers."""

import datetime as dt

from django.utils import timezone

from teatree.core.intake.standing_start import start_on_standing_yes
from teatree.core.models import TaskAttempt, Ticket
from teatree.core.models.task_cancel_source import operator_cancel_q
from teatree.core.models.wait_types import TicketWait
from teatree.started_tickets.waits import SWEEP_SET_BY

#: How many tickets one pass reads the issue of and may start; the others wait for a later pass.
STARTS_PER_PASS = 3
REREAD_AFTER = dt.timedelta(hours=1)
READ_KEY = "factory_started_ticket_ended_wait_read"
NOT_THE_FACTORYS = "its issue is not assigned to the factory account alone"
_CLOSED = "its issue is closed"


def ended_at(ticket: Ticket, now: dt.datetime) -> dt.datetime | None:
    """When the wait a person dated on *ticket* ended, while nothing was started or stopped since; else ``None``."""
    until = ticket.wait_until()
    if ticket.role != Ticket.Role.AUTHOR or until is None or until > now:
        return None
    if ticket.wait_set_at(by=SWEEP_SET_BY) is not None or _acted_on_since(ticket, until):
        return None
    return until


def _acted_on_since(ticket: Ticket, until: dt.datetime) -> bool:
    """A task created or a stop given after the wait ended decides the ticket as it does without a wait."""
    stopped = TaskAttempt.objects.effective().filter(operator_cancel_q(), task__ticket=ticket, ended_at__gt=until)
    return ticket.tasks.filter(created_at__gt=until).exists() or stopped.exists()


def _wait_at_read(ticket: Ticket) -> TicketWait | None:
    """Get the dated wait even after expiry; the ticket model owns the shape of the stored record."""
    return ticket.active_wait(dt.datetime.min.replace(tzinfo=dt.UTC))


def _read(ticket: Ticket) -> dict[str, str]:
    raw = (ticket.extra or {}).get(READ_KEY)
    return raw if isinstance(raw, dict) and raw.get("wait") and raw["wait"] == _wait_at_read(ticket) else {}


def left_to_the_usual_rules(ticket: Ticket) -> bool:
    """Its issue was read closed after the wait ended, so the evidence decides it as for any other ticket."""
    return held_reason(ticket) == _CLOSED and read_is_fresh(ticket, timezone.now())


def held_reason(ticket: Ticket) -> str:
    """Why the last read of its issue left *ticket* neither started nor retired; ``""`` when it was never read."""
    return _read(ticket).get("why", "")


def read_is_fresh(ticket: Ticket, now: dt.datetime) -> bool:
    try:
        age = now - dt.datetime.fromisoformat(_read(ticket).get("at", ""))
    except (TypeError, ValueError, OverflowError):
        return False
    return dt.timedelta() <= age < REREAD_AFTER


def keep_held(ticket: Ticket, *, issue_open: bool, issue_closed: bool) -> str:
    """``""`` when the factory may queue the next phase itself, else the reason it may not, recorded on the ticket."""
    if issue_closed:
        why = _CLOSED
    elif not issue_open:
        why = "its issue could not be read"
    else:
        why = "" if start_on_standing_yes(ticket) else NOT_THE_FACTORYS
    if why:
        ticket.merge_extra(
            set_keys={READ_KEY: {"at": timezone.now().isoformat(), "why": why, "wait": _wait_at_read(ticket)}}
        )
    return why
