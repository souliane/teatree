"""The one run of a ticket's pre-start check, for the tickets it applies to."""

from typing import cast

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_wanted_record import WantedVerdict, is_judged


def decide_before_start(ticket: Ticket) -> WantedVerdict | None:
    """Run the one pre-start model step for *ticket*; ``None`` when it does not apply. Never call it under a lock."""
    if not is_judged(ticket):
        return None
    return cast("WantedVerdict", get_resolver("ticket_wanted")(ticket))
