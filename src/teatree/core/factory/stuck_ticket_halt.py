"""Durable ticket-level halt that expires when its inputs change."""

import logging

from teatree.core.modelkit.review_state import reviewed_head
from teatree.core.models import Ticket
from teatree.core.repair_loop import RepairHalt

logger = logging.getLogger(__name__)

REPEATED_PARK_THRESHOLD = 3


def _newest_task_pk(ticket: Ticket) -> int:
    newest = ticket.newest_task()
    return newest.pk if newest else 0


def ticket_halt_is_current(ticket: Ticket) -> bool:
    stamp = (ticket.extra or {}).get("stuck_halt")
    return (
        isinstance(stamp, dict)
        and stamp.get("newest_task") == _newest_task_pk(ticket)
        and stamp.get("reviewed_sha") == reviewed_head(ticket.extra)
        and stamp.get("state") == ticket.state
    )


def record_ticket_halt(ticket: Ticket, *, reason: str | RepairHalt) -> None:
    notice = reason.notice if isinstance(reason, RepairHalt) else reason
    ticket.merge_extra(
        set_keys={
            "stuck_halt": {
                "newest_task": _newest_task_pk(ticket),
                "reviewed_sha": reviewed_head(ticket.extra),
                "state": Ticket.objects.values_list("state", flat=True).get(pk=ticket.pk),
                "reason": notice,
            }
        }
    )
    logger.warning("Stuck ticket %s stopped redispatching: %s", ticket.pk, notice)
