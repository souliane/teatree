"""Decisions about a posted review request: its approvals and its Slack check."""

from typing import TYPE_CHECKING

from teatree.core.models import PullRequest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import INBOX_LOOP
from teatree.loop.scanners.event_reactions.subject import request_subject
from teatree.loop.scanners.pr_approvals import PrApprovalScanner

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent


def settle_approval(event: "IncomingEvent") -> list[ScanSignal]:
    """An approval or its withdrawal moves the followed rows of the merge request as the approval poll does."""
    if (ref := request_subject(event)) is None:
        return []
    rows = list(
        PullRequest.objects.approval_followed().for_pr(slug=ref.project, pr_id=ref.iid).select_related("ticket")
    )
    return [
        signal
        for overlay in dict.fromkeys(row.overlay for row in rows)
        for signal in PrApprovalScanner(overlay=overlay).settle([row for row in rows if row.overlay == overlay])
    ]


APPROVAL_SETTLED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"approved", "unapproved", "approval", "unapproval"}),
    loop=INBOX_LOOP,
    handle=settle_approval,
)

REACTIONS: tuple[EventHandler, ...] = (APPROVAL_SETTLED,)
