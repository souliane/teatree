"""May a ticket's disk go? The answer the database rung of the reclaim ladder asks about each ticket.

A ticket's disk is kept while a task of it is pending or claimed, while a slot occupies its checkout, and while an open
ticket had task activity within the idle window. A delivered, merged, closed or recorded ticket is not kept at all.
"""

from datetime import datetime, timedelta

from teatree.core.models import Task, Ticket, Worktree

TERMINAL_STATES = frozenset(
    {Ticket.State.MERGED, Ticket.State.IGNORED, Ticket.State.DELIVERED, Ticket.State.RETRO_RECORDED}
)


def last_task_activity(ticket: Ticket) -> datetime | None:
    latest = ticket.newest_task()
    if latest is None:
        return None
    stamps = [stamp for stamp in (latest.heartbeat_at, latest.claimed_at, latest.created_at) if stamp]
    return max(stamps, default=None)


def has_live_task(ticket: Ticket) -> bool:
    return Task.objects.filter(ticket=ticket, status__in=[Task.Status.PENDING, Task.Status.CLAIMED]).exists()


def worktree_kept(worktree: Worktree, now: datetime, window: timedelta) -> bool:
    ticket = worktree.ticket
    if has_live_task(ticket):
        return True
    last = last_task_activity(ticket)
    if ticket.state not in TERMINAL_STATES and last is not None and now - last < window:
        return True
    return bool(worktree.occupied_by)
