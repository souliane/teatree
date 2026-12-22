"""A push onto a ticket's open merge request sends only a head the ticket's own review passed."""

import logging
from typing import Final

from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.review.pushed_head_look import on_no_delivery_ticket, review_owed_at
from teatree.started_tickets.factory_branch import checkout_row

REVIEW_FIRST: Final = "the branch's open merge request takes a new head only once its ticket's review passed that head"
logger = logging.getLogger(__name__)


def review_verdict(repo: str, branch: BranchRef) -> PushVerdict | None:
    """The hold on a head no passing review judged, when the checkout's ticket has an open merge request.

    A branch no delivery ticket owns goes through, as it does before its merge request opens.
    """
    row = checkout_row(repo, branch.name)
    ticket = None if row is None else row.ticket
    if row is None or ticket is None or on_no_delivery_ticket(ticket) or not has_open_merge_request(ticket):
        return None
    if not (owed := review_owed_at(ticket, branch.commit, repo=row.repo_path)):
        return None
    logger.info("%s of %s waits for its review: %s", branch.commit[:12], branch.name, owed)
    return PushVerdict(PushFailure.GATE_REFUSED, REVIEW_FIRST)
