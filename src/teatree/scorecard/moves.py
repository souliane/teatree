"""The moves of a ticket through its states: forward, backward, or a forward move already made once."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from teatree.core.models import Ticket
from teatree.core.models.transition import TicketTransition


class MoveKind(StrEnum):
    FORWARD = "forward"
    BACKWARD = "backward"
    REPEATED = "repeated"


@dataclass(frozen=True, slots=True)
class StateMove:
    at: datetime
    from_state: str
    to_state: str
    trigger: str
    kind: MoveKind


def state_moves(ticket_id: int) -> tuple[StateMove, ...]:
    """Every real move of the ticket, oldest first; a row whose two states are equal records no move."""
    rows = (
        TicketTransition.objects.filter(ticket_id=ticket_id)
        .state_edges()
        .order_by("created_at", "pk")
        .values_list("created_at", "from_state", "to_state", "triggered_by")
    )
    seen: set[tuple[str, str]] = set()
    moves: list[StateMove] = []
    for at, from_state, to_state, trigger in rows:
        if Ticket.state_retreats(from_state, to_state):
            kind = MoveKind.BACKWARD
        elif (from_state, to_state) in seen:
            kind = MoveKind.REPEATED
        else:
            kind = MoveKind.FORWARD
        seen.add((from_state, to_state))
        moves.append(StateMove(at, from_state, to_state, trigger, kind))
    return tuple(moves)
