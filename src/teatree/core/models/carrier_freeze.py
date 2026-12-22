"""A declared merge round freezes its member tickets while the carrier PR is open."""

from typing import TYPE_CHECKING, cast

from django.apps import apps

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.repo_expansion import TicketRepoExtra
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.pull_request import PullRequest
    from teatree.core.models.ticket import Ticket

FROZEN_PHASES = frozenset({"coding", "debugging"})


class TicketCarrierExtra(TicketRepoExtra, total=False):
    carries: list[str]
    carried_by: str
    carried_checked_at: str


def carried_by_url(ticket: "Ticket") -> str:
    """The URL of the PR this ticket's work rides in, open or merged; ``""`` when it rides in none."""
    return str((ticket.extra or {}).get("carried_by") or "")


def carry(ticket: "Ticket", carrier_url: str) -> None:
    """Record *carrier_url* as the PR this ticket rides in; a merged ticket keeps the carrier it was settled through."""
    if ticket.state in type(ticket).merged_states() and carried_by_url(ticket) not in {"", carrier_url}:
        return
    ticket.merge_extra(set_keys={"carried_by": carrier_url})


def an_author_ticket_rides_in(ref: PrRef) -> bool:
    """Whether the work of an author ticket rides in the request *ref* names (:meth:`PrRef.same_pr`)."""
    tickets = apps.get_model("core", "Ticket").objects.filter(role="author", extra__has_key="carried_by")
    carriers = (pr_ref_from_url(carried_by_url(ticket)) for ticket in tickets)
    return any(carrier is not None and carrier.same_pr(ref) for carrier in carriers)


def release_carry(ticket: "Ticket", carrier_url: str) -> None:
    """Drop the carry only while it still names *carrier_url*; a newer carrier is never released by an older round."""
    if carried_by_url(ticket) == carrier_url:
        ticket.merge_extra(pop_keys=["carried_by"])


def frozen_by_carrier(ticket: "Ticket") -> str | None:
    """The URL of the open carrier PR freezing *ticket*, else ``None``; a carrier ticket is never frozen."""
    carrier_url = carried_by_url(ticket)
    if (ticket.extra or {}).get("carries") or not carrier_url:
        return None
    pull_request = cast("type[PullRequest]", apps.get_model("core", "PullRequest"))
    live_states = (
        pull_request.State.OPEN,
        pull_request.State.REVIEW_REQUESTED,
        pull_request.State.APPROVED,
    )
    return carrier_url if pull_request.objects.filter(url=carrier_url, state__in=live_states).exists() else None


def refuse_frozen_mint(ticket: "Ticket", *, phase: str) -> None:
    if normalize_phase(phase) not in FROZEN_PHASES or (carrier_url := frozen_by_carrier(ticket)) is None:
        return
    msg = (
        f"ticket {ticket.pk} is frozen by carrier {carrier_url}: its {normalize_phase(phase)} work lands in the "
        f"carrier's merge round, so mint nothing until the carrier closes or merges"
    )
    raise InvalidTransitionError(msg)
