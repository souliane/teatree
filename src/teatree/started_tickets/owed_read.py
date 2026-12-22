"""A failed recovery read gets one more pass, then waits until its next scheduled read."""

import datetime as dt
import logging

from django.db import transaction

from teatree.core.models import Ticket
from teatree.core.models.stall_escalation import recovery_route
from teatree.core.repair_loop import STALL_REPEAT_THRESHOLD
from teatree.started_tickets import phases, waits

logger = logging.getLogger(__name__)

_KEY = "owed_recovery_read"


def waiting(ticket: Ticket, now: dt.datetime) -> waits.Wait | None:
    if not (ticket.extra or {}).get(_KEY) or ticket.wait_set_at(by=waits.SWEEP_SET_BY) is None:
        return None
    return waits.recorded(ticket, now)


def succeeded(ticket: Ticket, step: str) -> None:
    recorded = (ticket.extra or {}).get(_KEY)
    if recorded and recorded["step"] == step:
        with transaction.atomic():
            locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
            if (locked.extra or {}).get(_KEY) == recorded:
                locked.merge_extra(pop_keys=[_KEY])
                ticket.extra = locked.extra


def failed(ticket: Ticket, step: str, reason: str, *, until: dt.datetime, phase: str = "") -> str:
    newest = ticket.newest_task()
    task_pk = newest.pk if newest else 0
    before = (ticket.extra or {}).get(_KEY)
    previous = before["attempts"] if before and (before["step"], before["task"]) == (step, task_pk) else 0
    attempts = previous + 1
    retry = f"{step} failed ({attempts} attempts): {reason}"
    if attempts >= STALL_REPEAT_THRESHOLD:
        owed_phase = phase or (newest.phase if newest else phases.STATE_PHASE.get(ticket.state, ""))
        retry += " " + recovery_route(ticket, owed_phase, newest).sentence
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if (
            locked.state != ticket.state
            or locked.extra != ticket.extra
            or locked.active_wait()
            or locked.newest_task() != newest
        ):
            return "none: the ticket changed since the failed read"
        locked.merge_extra(set_keys={_KEY: {"step": step, "task": task_pk, "attempts": attempts, "reason": reason}})
        if attempts >= STALL_REPEAT_THRESHOLD:
            retry = waits.renew_wait(locked, retry, until=until)
            logger.warning("Parked recovery of ticket %s: %s", ticket.pk, retry)
        else:
            retry += "; read again on the next tick"
        ticket.extra = locked.extra
    return f"none: {retry}"
