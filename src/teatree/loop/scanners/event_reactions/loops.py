"""The loop each reaction family runs in, spelled once, and how an event brings one forward.

The scanner package cannot import ``Domain`` (a cycle), so the names are spelled here and pinned to it by a test.
"""

from typing import TYPE_CHECKING

from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.views._webhook_persistence import wake_loop

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent

SHIP_LOOP = "ship"
INBOX_LOOP = "inbox"
REVIEW_LOOP = "review"
FOLLOWUP_LOOP = "followup"
HOUSEKEEPING_LOOP = "housekeeping"
TICKETS_LOOP = "tickets"
ISSUE_IMPLEMENTER_LOOP = "issue_implementer"
BACKLOG_SWEEP_LOOP = "backlog_sweep"
NEWS_LOOP = "news"


def wake_kind(source: str, loop: str, event_name: str) -> str:
    """The counter an event's wake of *loop* is counted under: the one durable trace of an event handled at once."""
    return f"{source}:woke:{loop}:{event_name}"


def wake(event: "IncomingEvent", loop: str) -> None:
    wake_loop(loop)
    count_ingest(wake_kind(event.source, loop, event.event_name))
