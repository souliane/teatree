"""Rows for the scorecard tests: tickets, transitions and tasks at literal moments."""

import datetime as dt

from teatree.core.models import Session, Task, Ticket
from teatree.core.models.transition import TicketTransition

OVERLAY = "t3-teatree"
T0 = dt.datetime(2026, 11, 5, 0, 0, tzinfo=dt.UTC)


def at(hours: float, *, base: dt.datetime = T0) -> dt.datetime:
    return base + dt.timedelta(hours=hours)


def ticket(number: int, *, state: str = Ticket.State.WORK_STARTED) -> Ticket:
    return Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay=OVERLAY,
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{number}",
    )


def move(row: Ticket, from_state: str, to_state: str, when: dt.datetime, trigger: str = "") -> TicketTransition:
    transition = TicketTransition.objects.create(
        ticket=row, from_state=from_state, to_state=to_state, triggered_by=trigger
    )
    TicketTransition.objects.filter(pk=transition.pk).update(created_at=when)
    return transition


def task(
    row: Ticket,
    phase: str,
    *,
    created: dt.datetime,
    admitted: dt.datetime | None = None,
    status: str = Task.Status.COMPLETED,
) -> Task:
    session = Session.objects.create(ticket=row, agent_id=phase)
    made = Task.objects.create(ticket=row, session=session, phase=phase, status=status, admitted_at=admitted)
    Task.objects.filter(pk=made.pk).update(created_at=created)
    made.refresh_from_db()
    return made
