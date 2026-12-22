"""The mailbox reads of :mod:`teatree.outlook.outlook` as tools on the teatree MCP server: the asker's own mail."""

from collections.abc import Callable

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.core.overlay import McpTool
from teatree.mcp.access import ToolAccess, ToolClass, current_caller
from teatree.outlook import outlook
from teatree.user_secrets import personal_mailbox

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_OWN_MAILBOX = ToolAccess(ToolClass.READ_ANY)

INSTRUCTIONS = (
    "- outlook_messages(search, since, until, limit): YOUR OWN mailbox's sent and received mail, newest first, "
    "each with its internet message id; drafts are never returned.\n"
    "- outlook_message(message_id): one mail with its body as text.\n"
    "- outlook_events(start, end, subject, limit): calendar occurrences in a window, times in UTC.\n"
    "  All three only read, and only your own: connect Microsoft on your dashboard secrets page first. A failure "
    "reads `outlook exit <N> (<reason>): <detail>`; exit 3 means the registration or your connection is missing, "
    "never that the mailbox is empty."
)


async def _read[Result](read: Callable[[outlook.Mailbox], Result]) -> Result:
    try:
        return await sync_to_async(
            lambda: read(personal_mailbox.open_for(current_caller().key)), thread_sensitive=True
        )()
    except outlook.OutlookReadError as failure:
        msg = f"outlook exit {outlook.exit_code_for(failure)} ({failure.reason}): {failure}"
        raise ToolError(msg) from failure


async def outlook_messages(*, search: str = "", since: str = "", until: str = "", limit: int = 25) -> list[outlook.Row]:
    """Sent and received mail of the mailbox, newest first; drafts are never returned.

    ``search`` is Outlook's own query text (a word, ``subject:offer``, ``from:name``). ``since`` and
    ``until`` take an ISO date or time; with ``search`` they bound whole days. Each mail carries its id
    (for ``outlook_message``), internet message id, sender, recipients, times, subject and a preview.
    """
    return await _read(lambda mailbox: mailbox.messages(search=search, since=since, until=until, limit=limit))


async def outlook_message(message_id: str) -> outlook.Row:
    """One mail by the id ``outlook_messages`` gave, with its body as text."""
    return await _read(lambda mailbox: mailbox.message(message_id))


async def outlook_events(*, start: str, end: str, subject: str = "", limit: int = 100) -> list[outlook.Row]:
    """Calendar occurrences between ``start`` and ``end`` (ISO date or time), oldest first, times in UTC.

    ``subject`` keeps the occurrences whose subject holds that text, in any case. A recurring meeting
    comes back once per occurrence in the window.
    """
    return await _read(lambda mailbox: mailbox.events(start=start, end=end, subject=subject, limit=limit))


TOOLS = (
    McpTool("outlook_messages", outlook_messages, _READ_ONLY, access=_OWN_MAILBOX),
    McpTool("outlook_message", outlook_message, _READ_ONLY, access=_OWN_MAILBOX),
    McpTool("outlook_events", outlook_events, _READ_ONLY, access=_OWN_MAILBOX),
)
