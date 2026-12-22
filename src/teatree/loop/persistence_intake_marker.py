"""The claimed-issue marker an intake leaves: abandoned when no ticket opens, linked to the ticket that does."""

from functools import partial

from django.db import transaction

from teatree.core.fleet import wire
from teatree.core.models import ImplementedIssueMarker, Ticket


def abandon_provisional(marker: ImplementedIssueMarker) -> None:
    marker.state = ImplementedIssueMarker.State.ABANDONED
    marker.save(update_fields=["state"])
    transaction.on_commit(partial(wire.release_issue_claim, marker))


def link_claimed_marker(ticket: Ticket, issue_url: str, *, provisional: ImplementedIssueMarker | None = None) -> None:
    """Link the claimed marker to its new Ticket and advance it to ``TICKET_CREATED``.

    This handler is the intended (and, before now, the only) writer of the
    ``TICKET_CREATED`` state — the claim path leaves the marker ``DISPATCHED``.
    Every ``State.terminal()`` marker is excluded so a re-tick on an issue already
    completed, abandoned or declined can never resurrect one into the budget.
    """
    markers = ImplementedIssueMarker.objects.filter(issue_url=issue_url)
    if provisional is not None:
        markers = markers.filter(pk=provisional.pk)
    markers.exclude(state__in=ImplementedIssueMarker.State.terminal()).update(
        ticket=ticket, state=ImplementedIssueMarker.State.TICKET_CREATED
    )
