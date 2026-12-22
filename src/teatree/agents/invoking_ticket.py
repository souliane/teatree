import asyncio
from pathlib import Path

from teatree.agents.live_delivery import TICKET_ID_ENV
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.core.invocation_cwd import standing_directory
from teatree.core.models import Ticket, Worktree
from teatree.utils.agent_spawn_marker import is_dispatched_agent_process
from teatree.utils.env import getenv


def _ticket_by_pk(value: str) -> Ticket | None:
    return Ticket.objects.filter(pk=int(value)).first() if value.isdecimal() else None


def resolve_invoking_ticket(*, cwd: Path | None = None) -> Ticket | None:
    client = MailboxClient.from_env()
    if client is not None:
        try:
            room = asyncio.run(client.self_identity()).get("room", "")
        except (OSError, RuntimeError, ValueError):
            room = ""
        if ticket := _ticket_by_pk(room):
            return ticket
    if ticket := _ticket_by_pk(getenv(TICKET_ID_ENV)):
        return ticket
    # A dispatched agent's ticket is the one its dispatcher bound; its working directory proves nothing.
    if is_dispatched_agent_process():
        return None
    return _ticket_of_checkout((cwd or standing_directory()).resolve())


def _ticket_of_checkout(path: Path) -> Ticket | None:
    """The ticket of the deepest registered checkout holding *path*, or ``None`` when two tickets share that checkout.

    A row registered at the home directory or above it holds every path a person works in, so it names no ticket.
    """
    home = Path.home().resolve()
    holding: list[tuple[int, Ticket]] = []
    for worktree in Worktree.objects.exclude(extra__worktree_path__isnull=True).select_related("ticket"):
        if not worktree.worktree_path:
            continue
        checkout = Path(worktree.worktree_path).resolve()
        if path.is_relative_to(checkout) and not home.is_relative_to(checkout):
            holding.append((len(checkout.parts), worktree.ticket))
    if not holding:
        return None
    deepest = max(depth for depth, _ in holding)
    tickets = {ticket.pk: ticket for depth, ticket in holding if depth == deepest}
    return next(iter(tickets.values())) if len(tickets) == 1 else None
