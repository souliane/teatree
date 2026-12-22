"""The ``ticket_start`` tool: the coordinator run the broker bound to this server starts the tickets an admin named."""

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError

from teatree.mcp.agent_mailbox import MailboxClient


async def ticket_start(tickets: list[str], reason: str = "") -> list[dict[str, str]]:
    """Start the tickets an admin named in a Slack message to you: approve each and begin its planning.

    Call it only for tickets the admin asked to start. ``tickets`` are ticket ids, issue numbers, issue URLs or
    ``owner/repo#n``, at most 20 a call; pass the issue link when a bare number could be either an id or an issue
    number. Only the coordinator run answering a stored message of an admin may call it, and the call takes no id of the
    message. A ticket starts only when that message names it: by its issue link or ``owner/repo#n``, or by a number that
    reads as one ticket. One an admin answered never needs its link. An issue with no ticket yet starts from its issue
    link in that message when intake scans its repo. One outcome per ticket: started, already started
    (left alone), or refused with the reason. ``reason`` is one short line for planning.
    """
    from teatree.core.answering.admin_message_start import ROUTE, AdminStartRefusedError, start_tickets

    client = MailboxClient.from_env()
    if client is None:
        msg = f"ticket_start refused: {ROUTE}: this session is bound to no coordinator run"
        raise ToolError(msg)
    try:
        task_pk = await client.task_id()
    except ToolError as unbound:
        msg = f"ticket_start refused: {ROUTE}: {unbound}"
        raise ToolError(msg) from unbound

    def start() -> list[dict[str, str]]:
        try:
            outcomes = start_tickets(task_pk, tickets, reason=reason)
        except AdminStartRefusedError as refused:
            msg = f"ticket_start refused: {refused}"
            raise ToolError(msg) from refused
        return [{"ticket": item.ref, "status": item.status.value, "detail": item.detail} for item in outcomes]

    return await sync_to_async(start, thread_sensitive=True)()
