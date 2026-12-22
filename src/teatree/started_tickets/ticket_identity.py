import os

from teatree.core.forge_url import is_synthetic_ticket_url
from teatree.core.invocation_cwd import invocation_cwd
from teatree.core.models import Ticket
from teatree.core.worktree.path_lookup import match_worktree_by_path

ROOM_ENV = "FACTORY_AGENT_ROOM"


def agent_room_env(ticket_id: int) -> dict[str, str]:
    return {ROOM_ENV: str(ticket_id)}


def work_ticket(ticket: Ticket | None) -> Ticket | None:
    """*ticket*, unless it anchors a recurring schedule: that work's messages are factory-wide."""
    return None if ticket is None or is_synthetic_ticket_url(ticket.issue_url) else ticket


def room_ticket(room: str) -> Ticket | None:
    return Ticket.objects.filter(pk=int(room)).first() if room.isdecimal() else None


def worktree_ticket() -> Ticket | None:
    try:
        cwd = invocation_cwd()
    except OSError:
        return None
    worktree = match_worktree_by_path(str(cwd))
    return None if worktree is None else worktree.ticket


def invoking_ticket(room: str = "") -> Ticket | None:
    """The ticket of the run asking: the room the MCP mailbox or the runner's env names, else its worktree's."""
    return work_ticket(room_ticket(room or os.environ.get(ROOM_ENV, "")) or worktree_ticket())
