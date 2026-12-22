"""Whether the checkouts of a task hold work no remote has: the overlay that owns the remote answers."""

import logging
from typing import TYPE_CHECKING

from teatree.agents.result_schema import AgentResultBlob
from teatree.core.modelkit.phases import CHECKOUT_PHASES, normalize_phase
from teatree.core.models import Task, Ticket
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)


def _overlay_answer() -> "Callable[[str, str], str] | None":
    from teatree.core.overlay_loader import get_all_overlays

    return next(filter(None, (overlay.unpublished_work for overlay in get_all_overlays().values())), None)


def unpublished_work(path: str, branch: str) -> str:
    """Why *branch* of *path* owes a push no remote has yet, or ``""``; with no overlay answering, nothing waits."""
    hook = _overlay_answer()
    return "" if hook is None else str(hook(path, branch))


def proved_published(ticket: Ticket) -> bool:
    """Whether an overlay read every branch checkout of *ticket* as on its remote; no answer or no checkout is a no."""
    if _overlay_answer() is None or not ticket.worktrees.exclude(branch="").exists():
        return False
    try:
        return not record_publication(ticket)
    except Exception:
        logger.exception("Ticket %s: whether its checkouts are published could not be read", ticket.pk)
        return False


def prepare_publication(task: Task, *, phase: str) -> str | None:
    """Read the checkout's publication state before the attempt takes its claim lock."""
    if normalize_phase(phase or task.phase) not in CHECKOUT_PHASES:
        return None
    try:
        return _publication_reason(task.ticket)
    except Exception:
        logger.exception("Task %s: whether its checkouts are published could not be read", task.pk)
        return None


def stamp_publication(task: Task, result: AgentResultBlob, reason: str | None) -> None:
    if reason is None:
        return
    _stamp_ticket(task.ticket, reason)
    if reason:
        result.update({UNPUBLISHED_CHECKOUT_KEY: reason})


def record_publication(ticket: Ticket) -> str:
    """Read whether a checkout owes a push and record that fact."""
    reason = _publication_reason(ticket)
    _stamp_ticket(ticket, reason)
    return reason


def _publication_reason(ticket: Ticket) -> str:
    rows = ticket.worktrees.order_by("pk")
    return next(filter(None, (unpublished_work(row.worktree_path, row.branch) for row in rows if row.branch)), "")


def _stamp_ticket(ticket: Ticket, reason: str) -> None:
    if reason:
        ticket.merge_extra(set_keys={UNPUBLISHED_CHECKOUT_KEY: reason})
    else:
        ticket.merge_extra(pop_keys=[UNPUBLISHED_CHECKOUT_KEY])
