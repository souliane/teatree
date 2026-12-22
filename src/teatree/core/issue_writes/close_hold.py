"""Why a ticket on an issue keeps the issue from being closed: work in flight, or a state past planning.

A closer that runs on its own (``automatic``) also waits out a hand delivery's lease; a close someone ordered does not.
"""

from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING

from teatree.core.models.external_delivery import live_lease_expiry

if TYPE_CHECKING:
    from teatree.core.models import Ticket


@dataclass(frozen=True, slots=True)
class _Hold:
    reason: str
    clears_itself: bool = False


def ticket_hold(ticket: "Ticket", *, automatic: bool = False) -> str:
    hold = _hold(ticket, automatic=automatic)
    return hold.reason if hold else ""


def retirement_hold(ticket: "Ticket") -> str:
    """What an automatic retirement reports for a ticket it keeps, with the hand action the hold needs if any."""
    hold = _hold(ticket, automatic=True)
    if hold is None or hold.clears_itself:
        return hold.reason if hold else ""
    return f"{hold.reason}; reopen the issue or ignore the ticket by hand"


def _hold(ticket: "Ticket", *, automatic: bool) -> _Hold | None:
    states = ticket.State
    behind_work = (
        states.PLAN_RECORDED,
        states.CODED,
        states.TESTED,
        states.SELF_REVIEWED,
        states.PR_OPENED,
        states.REVIEW_REQUESTED,
    )
    if ticket.admin_expedited():
        return _Hold("is expedited")
    if ticket.has_active_work():
        return _Hold("has pending or claimed work")
    if ticket.state in behind_work:
        return _Hold(f"is already {ticket.state}")
    if automatic and (until := live_lease_expiry(ticket)) is not None:
        return _Hold(
            f"waits for its hand delivery's lease (until {until.astimezone(UTC):%Y-%m-%d %H:%M} UTC) and needs nothing",
            clears_itself=True,
        )
    return None
