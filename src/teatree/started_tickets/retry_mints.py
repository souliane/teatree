"""What a retry mints for a ticket with no plan, and the one outcome of a mint a wait or a hold refused."""

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.factory.task_relevance import past_the_phase
from teatree.core.models import InvalidTransitionError, Task, TaskIrrelevantError, Ticket, TicketWaitingError


def plan_first(ticket: Ticket, reason: str) -> Task:
    """The planning task a never-planned ticket owes before a retry; built code or a refused mint raises the refusal."""
    if ticket.state in Ticket.rework_source_states():
        raise TaskIrrelevantError(past_the_phase(ticket.state, "planning"))
    return create_phase_task(ticket, phase="planning", agent_id="planning", reason=reason)


def waits_out(refused: InvalidTransitionError) -> str:
    """A wait or a hold refused the mint: try again after it, parking, spending and asking nothing; else ``""``."""
    return f"none: {refused}" if isinstance(refused, TicketWaitingError) else ""
