"""A ship its own checks refused, taken back: nothing was pushed or opened, so the ticket is not shipped either."""

import logging

from django.db import transaction

from teatree.core.models import Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.runners.base import RunnerResult
from teatree.core.runners.ship import SHIP_CHECKS_REFUSED

logger = logging.getLogger(__name__)


def take_back_when_refused(ticket_id: int, result: RunnerResult) -> None:
    """Return the ticket whose checks refused the ship to the state before it, and hand the refusal to a new run.

    Any other failure leaves the ticket as it is. The refusal is kept for the commit, so that run's completion ships it
    again only once ``pr create`` passed, a person waived the check, or the head moved.
    """
    if result.code != SHIP_CHECKS_REFUSED:
        return
    before = Ticket.objects.get(pk=ticket_id)
    with before.read_git_before_scheduling(), transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket_id)
        if ticket.state != Ticket.State.PR_OPENED:
            return
        ticket.withdraw_ship()
        ticket.save()
        ticket.release_sweep_wait()  # the sweep's wait for a request that will not come would hold the new run
        reason = f"The ship checks refused this change, so no pull request is open: {result.detail}"
        try:
            ticket.schedule_shipping(reason=reason)
        except InvalidTransitionError as exc:
            logger.warning("Ticket %s was taken back from its ship, and no shipping was queued: %s", ticket_id, exc)
