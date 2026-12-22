"""Read what a write window needs before it opens, reviewer PR states and git, and reuse it only for that window."""

from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from teatree.core.models import Ticket
from teatree.core.models.ticket_external_review import read_review_pr_state
from teatree.core.models.ticket_review_admission import preread_admission_facts

_STATES: ContextVar[dict[int, str] | None] = ContextVar("started_ticket_review_states", default=None)


def preread_pr_state(ticket: Ticket) -> str | None:
    states = _STATES.get()
    return None if states is None else states.get(ticket.pk)


@contextmanager
def review_states(tickets: Iterable[Ticket]) -> Iterator[None]:
    """Read each reviewer ticket's PR state and its admission facts now, for the write window opened inside."""
    reviewers = [ticket for ticket in tickets if ticket.role == Ticket.Role.REVIEWER]
    states = {ticket.pk: state for ticket in reviewers if (state := read_review_pr_state(ticket)) is not None}
    token = _STATES.set(states)
    try:
        with preread_admission_facts(reviewers):
            yield
    finally:
        _STATES.reset(token)


@contextmanager
def read_before_scheduling(tickets: list[Ticket]) -> Iterator[None]:
    """Read what ``phases.schedule`` reads for *tickets* now, before the write window it schedules in opens."""
    with ExitStack() as reads:
        reads.enter_context(review_states(tickets))
        for ticket in tickets:
            reads.enter_context(ticket.read_git_before_scheduling())
        yield
