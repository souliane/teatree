"""The liveness guard every opportunistic destructive reaper consults before it deletes a worktree's state.

A worktree is protected while its ticket has a live session or an active/claimed task, while the ticket carries a live
external-delivery lease, while an E2E/evidence run touched it within :data:`E2E_RECENT_MINUTES`
(``Worktree.last_e2e_run``), and while it is explicitly pinned (``extra['reaper_pinned']``). Explicit and FSM-driven
teardown bypasses this; opportunistic reaps respect it. The ticket half, :func:`ticket_in_use_reason`, is also what
``workspace relocate`` and checkout disposal read, and :func:`tickets_in_use` is the same rule over a page of tickets.
"""

from collections.abc import Collection
from datetime import datetime, timedelta

from django.utils import timezone

from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.external_delivery import live_external_delivery_q, under_external_delivery
from teatree.core.models.types import validated_worktree_extra

E2E_RECENT_MINUTES = 60


def ticket_in_use_reason(ticket: Ticket) -> str | None:
    """Why *ticket*'s checkouts are in use: loop work on it, or a hand delivery whose lease is live."""
    if ticket.has_active_work():
        return "ticket has a live session or active/claimed task"
    return _lease_reason(ticket)


def tickets_in_use(ticket_ids: Collection[int]) -> set[int]:
    """The tickets of *ticket_ids* :func:`ticket_in_use_reason` names in use, in three queries however many."""
    live_sessions = Session.objects.filter(ticket_id__in=ticket_ids).live().values_list("ticket_id", flat=True)
    active_tasks = Task.objects.filter(ticket_id__in=ticket_ids, status__in=Task.Status.active())
    leased = Ticket.objects.filter(live_external_delivery_q(field_prefix=""), pk__in=ticket_ids)
    return {*live_sessions, *active_tasks.values_list("ticket_id", flat=True), *leased.values_list("pk", flat=True)}


def active_delivery_keep_reason(worktree: Worktree, *, now: datetime | None = None) -> str | None:
    """Why the worktree-level guards keep *worktree* (lease, recent E2E run, pin), or ``None``.

    The FSM-done reaper folds this in unconditionally: the merge mints no lease, E2E run or pin, so unlike a busy
    ticket it is never an FSM-ceremony false positive.
    """
    return _lease_reason(worktree.ticket) or _worktree_keep_reason(worktree, now=now)


def worktree_protects_against_reap(worktree: Worktree, *, now: datetime | None = None) -> str | None:
    """The reason a destructive reaper must KEEP *worktree*, or ``None`` when it may reap."""
    return ticket_in_use_reason(worktree.ticket) or _worktree_keep_reason(worktree, now=now)


def _lease_reason(ticket: Ticket) -> str | None:
    return "ticket carries a live external-delivery lease" if under_external_delivery(ticket) else None


def _worktree_keep_reason(worktree: Worktree, *, now: datetime | None) -> str | None:
    last_e2e = worktree.last_e2e_run
    if last_e2e is not None and last_e2e > (now or timezone.now()) - timedelta(minutes=E2E_RECENT_MINUTES):
        return "a recent E2E/evidence run touched it"
    if validated_worktree_extra(worktree.extra).get("reaper_pinned"):
        return "explicitly pinned (extra['reaper_pinned'])"
    return None


__all__ = [
    "E2E_RECENT_MINUTES",
    "active_delivery_keep_reason",
    "ticket_in_use_reason",
    "tickets_in_use",
    "worktree_protects_against_reap",
]
