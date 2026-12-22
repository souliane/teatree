"""Decisions on a merge, close or reopen: ticket state, merge reaction, merge audit, scorecard and smoke."""

from typing import TYPE_CHECKING

from teatree.backends.loader import pr_open_state
from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import PullRequest, Ticket
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.board_reconcile import settle_merged_or_closed
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import HOUSEKEEPING_LOOP
from teatree.loop.scanners.event_reactions.subject import request_subject

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent


class ForgeStateUnreadError(Exception):
    """The forge did not say whether the merge request is open, so nothing was settled and the event must retry."""


def settle_merge_request(event: "IncomingEvent") -> list[ScanSignal]:
    """A merged or closed merge request settles its rows and tickets on the forge's live state, as the board does.

    Its reviews are recorded settled too, so the head poll stops reading it.
    """
    from teatree.core.models.ticket_external_review import record_settled_reviews

    if (ref := request_subject(event)) is None:
        return []
    url = ref.url
    rows = PullRequest.objects.for_pr(slug=ref.project, pr_id=ref.iid)
    ticket_ids = list(rows.values_list("ticket_id", flat=True))
    if not url or not (ticket_ids or Ticket.objects.filter(issue_url__iexact=url).exists()):
        return []
    if (state := pr_open_state(url)) is PrOpenState.UNKNOWN:
        msg = f"the forge did not answer for {ref.project}!{ref.iid}"
        raise ForgeStateUnreadError(msg)
    rows.reconcile_forge_states(read_state=lambda _row_url: state)
    record_settled_reviews(url, state.value)
    transitions = settle_merged_or_closed(url=url, state=state, ticket_ids=ticket_ids)
    return [transition.signal() for transition in transitions if transition.applied]


MERGE_REQUEST_SETTLED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"merge", "close"}),
    loop=HOUSEKEEPING_LOOP,
    handle=settle_merge_request,
)

REACTIONS: tuple[EventHandler, ...] = (MERGE_REQUEST_SETTLED,)
