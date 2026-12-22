"""The phase a run's unpublished commits held back, minted once they are published or wait only for their review."""

import logging
from collections.abc import Collection

from teatree.core.models import Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.started_tickets import phases, stranded

logger = logging.getLogger(__name__)


def release_held_phase(
    ticket: Ticket, checkouts: list[stranded.Checkout], *, awaiting_review: Collection[str] = ()
) -> None:
    """Mint the held phase now, not after the sweep's idle grace.

    A checkout in *awaiting_review* is still ahead of its remote only because its push waits for the review of that
    head, which the held phase leads to, so it does not hold the phase back.
    """
    if (
        not checkouts
        or not stranded.holds_unpublished_commit(ticket)
        or ticket.tasks.filter(status__in=Task.Status.active()).exists()
        or any(checkout.reading() for checkout in checkouts if str(checkout.path) not in awaiting_review)
    ):
        return
    phase = phases.STATE_PHASE[ticket.state]
    ticket.merge_extra(pop_keys=[UNPUBLISHED_CHECKOUT_KEY])
    try:
        phases.schedule(ticket, phase)
    except InvalidTransitionError:
        logger.warning("Ticket %s: its %s task was refused after the push; the sweep decides", ticket.pk, phase)
