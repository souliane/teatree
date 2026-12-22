"""The transitions a coding task's completion takes its ticket through, and so the states coding acts in."""

from collections.abc import Callable

from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.self_review import SelfReview
from teatree.core.models.ticket import Ticket


def _always(_ticket: Ticket) -> bool:
    return True


def _held(ticket: Ticket) -> bool:
    return SelfReview.open_hold_for(ticket) is not None


#: The routes coding work takes, in the order they are tried, each with what it needs besides its source state.
_ROUTES: dict[str, Callable[[Ticket], bool]] = {
    "code": _always,
    "code_direct": has_plan_decision,
    "address_self_review": _held,
}
#: The re-test of a moved head comes last: it ends a coding round, it never asks for one.
CODING_TRANSITIONS = (*_ROUTES, "retest_after_new_head")
CODING_STATES = frozenset(state for name in CODING_TRANSITIONS for state in Ticket.transition_sources(name))


def coding_route(ticket: Ticket) -> str:
    """The transition coding work takes *ticket* through, '' when its state, plan or code review allows none."""
    return next(
        (
            name
            for name, allows in _ROUTES.items()
            if ticket.state in Ticket.transition_sources(name) and allows(ticket)
        ),
        "",
    )
