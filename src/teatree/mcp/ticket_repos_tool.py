"""The ``ticket_add_repos`` tool: the admin's coordinator adds repositories to a ticket already in flight."""

from typing import TypedDict

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.models import Ticket
from teatree.mcp.access import current_caller


class TicketReposResult(TypedDict):
    ticket: int
    added: list[str]
    repos: list[str]
    provisioning: str


async def ticket_add_repos(ticket: str, repos: list[str], reason: str) -> TicketReposResult:
    """Add repositories to a ticket that is already being worked, for the work the admin asked for.

    Only the admin's coordinator run, or an admin, may call it. ``ticket`` is a ticket id, an issue URL or
    ``owner/repo#n``; pass the issue link, as ``ticket_start`` does, because a bare number is read as an id first.
    ``repos`` are repositories the overlay declares: a name outside them refuses the whole call, and
    ``reason`` says why the ticket needs them. Names are only ever added, the call is safe to repeat, and it changes
    no task, claim or delivery owner: the run working on the ticket carries on. A worker job then checks out only
    the repositories that have no checkout, on the ticket's branch (an existing remote branch is built on). It
    returns the ticket's repositories as read back and ``provisioning``: ``queued``, ``not_needed`` or
    ``left_to_intake`` (the ticket has not provisioned yet, so its start checks them out). Never use
    ``workspace ticket --repos`` for this: it takes delivery of the ticket from the loop.
    """
    caller = current_caller()

    def expand() -> TicketReposResult:
        from teatree.core.intake.repo_expansion import ExpansionRefusedError, expand_in_flight

        try:
            row = Ticket.objects.resolve(ticket)
        except Ticket.DoesNotExist as missing:
            msg = f"ticket_add_repos refused: no ticket {ticket!r} is on record"
            raise ToolError(msg) from missing
        try:
            outcome = expand_in_flight(row, repos, reason=reason, by=caller.recorded_as)
        except ExpansionRefusedError as refused:
            msg = f"ticket_add_repos refused: {refused}"
            raise ToolError(msg) from refused
        return TicketReposResult(
            ticket=row.pk,
            added=list(outcome.added),
            repos=list(outcome.repos),
            provisioning=str(outcome.provisioning),
        )

    return await sync_to_async(expand, thread_sensitive=True)()
