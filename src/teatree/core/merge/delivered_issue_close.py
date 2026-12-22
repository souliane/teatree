"""A delivered ticket closes its own issue when the merge left it open: a merge request with no closing keyword."""

import logging

import httpx

from teatree.core.backend_protocols import IssueClose, IssueCloseReason
from teatree.core.backend_registry import get_backend_provider
from teatree.core.forge_url import is_forge_url, is_loop_row_url
from teatree.core.gates.closed_issue_dispatch_gate import IssueOpenState, open_state_from_payload
from teatree.core.issue_hygiene import IssueWriteConflictError, close_with_rationale
from teatree.core.models import Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils.url_slug import pr_ref_from_url
from teatree.visibility import stealth

logger = logging.getLogger(__name__)

CLOSED_KEY = "delivered_issue_close"
RATIONALE = "Its merge request merged and every acceptance item was verified, so the factory closed this issue."
STEALTH_RATIONALE = "Its merge request merged and every acceptance item was verified."


def _closes_an_issue(ticket: Ticket) -> bool:
    url = ticket.issue_url
    tracked = is_forge_url(url) and not is_loop_row_url(url) and pr_ref_from_url(url) is None
    done = ticket.role == Ticket.Role.AUTHOR and ticket.state == Ticket.State.DELIVERED
    return tracked and done and CLOSED_KEY not in (ticket.extra or {})


def close_delivered_issue(ticket: Ticket) -> str:
    """Close the still-open issue of a delivered *ticket*, once; the outcome, or ``""`` when nothing was decided.

    Delivery already held the rubric to every acceptance item, so no item is read again here. An issue somebody
    else filed is left to its closing keyword and recorded as ``external_refused``.
    """
    if not _closes_an_issue(ticket):
        return ""
    host = get_backend_provider().get_code_host_for_url(get_overlay(ticket.overlay or None), ticket.issue_url)
    if host is None:
        return ""
    try:
        state = open_state_from_payload(host.get_issue(ticket.issue_url))
    except (httpx.HTTPError, OSError, ValueError):
        logger.warning("The issue %s of delivered ticket %s could not be read", ticket.issue_url, ticket.pk)
        return ""
    if state is IssueOpenState.UNKNOWN:
        return ""
    outcome = "already_closed"
    if state is IssueOpenState.OPEN:
        try:
            closed = close_with_rationale(
                host=host,
                issue_url=ticket.issue_url,
                close=IssueClose(
                    STEALTH_RATIONALE if stealth(ticket.issue_url) else RATIONALE,
                    IssueCloseReason.COMPLETED,
                    "delivered_ticket_close",
                ),
            )
        except (IssueWriteConflictError, OutboundBlockedError) as held:
            logger.warning("The issue %s of delivered ticket %s stays open: %s", ticket.issue_url, ticket.pk, held)
            return ""
        outcome = closed.kind
    ticket.merge_extra(set_keys={CLOSED_KEY: outcome})
    return outcome
