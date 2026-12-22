"""Whether a TESTED ticket's checkout moved on after the head its testing ran at."""

from typing import TYPE_CHECKING, cast

from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models.plan_only_delta import only_test_plans_changed
from teatree.core.models.ticket_worktree_checks import delivery_head_sha, dispatch_worktree_path, mr_worktree_path

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

TESTED_HEAD_KEY = "tested_head"
FOLLOW_UP_PHASES = ("testing", "e2e", "e2e_reviewing", "reviewing")


def head_moved_since_testing(ticket: object) -> bool:
    row = cast("Ticket", ticket)
    live = delivery_head_sha(row)
    if not live:
        return False
    tested = str((row.extra or {}).get(TESTED_HEAD_KEY) or "")
    if tested and live.startswith(tested):
        return False
    return not _follow_up_in_flight(row) and not (tested and _only_plans_since(row, tested, live))


def _only_plans_since(ticket: "Ticket", tested: str, live: str) -> bool:
    checkout = mr_worktree_path(ticket) or dispatch_worktree_path(ticket)
    return only_test_plans_changed(checkout, tested, live, untouched_counts=False)


def _follow_up_in_flight(ticket: "Ticket") -> bool:
    phases = [spelling for phase in FOLLOW_UP_PHASES for spelling in phase_spellings(phase)]
    return ticket.tasks.filter(status__in=ticket.tasks.model.Status.active(), phase__in=phases).exists()
