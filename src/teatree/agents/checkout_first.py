"""A run that works in a checkout starts only once its ticket has one: its pod's mounts are fixed when it starts."""

import time
from typing import Final

from teatree.core.intake.ticket_checkout import check_out_named_repos
from teatree.core.modelkit.phases import CHECKOUT_PHASES, normalize_phase
from teatree.core.models import Task, Ticket
from teatree.core.models.task_checkout import task_checkout_path
from teatree.deploy_roles import in_control_plane

#: The recorded plan checks the ticket out in a job of its own, which usually ends seconds after the run is claimed.
WAIT_SECONDS: Final = 60.0
POLL_SECONDS: Final = 2.0
_IN_A_CHECKOUT: Final = CHECKOUT_PHASES | {"shipping"}


def missing_checkout_reason(task: Task, *, wait_seconds: float = WAIT_SECONDS) -> str:
    """``""`` once *task*'s checkout exists or it needs none, else why it has none; one nobody makes is made here."""
    ticket = task.ticket
    works_in_one = normalize_phase(task.phase) in _IN_A_CHECKOUT and ticket.role == Ticket.Role.AUTHOR
    if not (works_in_one and in_control_plane() and ticket.repos):
        return ""
    deadline = time.monotonic() + wait_seconds
    while not task_checkout_path(task):
        if time.monotonic() >= deadline:
            made = check_out_named_repos(ticket)
            return "" if task_checkout_path(task) else f"the ticket has no checkout yet: {made.detail}"
        time.sleep(POLL_SECONDS)
    return ""
