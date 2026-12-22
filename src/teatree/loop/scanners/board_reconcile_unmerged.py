"""Rule U: an author ticket marked merged while a pull request of its own is still open goes back to pr_opened."""

from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING

from django_fsm import can_proceed

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import PullRequest, Ticket
from teatree.loop.scanners.board_reconcile_apply import collect, planned, scoped
from teatree.loop.scanners.board_reconcile_report import BoardAction, BoardTransition

if TYPE_CHECKING:
    from django.db.models import QuerySet

_REASON = "a pull request of its own is still open"


def unmerged_transitions(*, overlay: str, dry_run: bool, states: Mapping[str, str]) -> list[BoardTransition]:
    open_urls = [url for url, state in states.items() if state == PrOpenState.OPEN]
    live_rows = PullRequest.objects.live().filter(url__in=open_urls)
    live = live_rows.values("ticket_id")
    candidates = scoped(Ticket.objects.filter(role=Ticket.Role.AUTHOR, state=Ticket.State.MERGED, pk__in=live), overlay)
    return collect(candidates.order_by("pk"), partial(_reopen, dry_run=dry_run, live_rows=live_rows))


def _reopen(ticket: Ticket, *, dry_run: bool, live_rows: "QuerySet[PullRequest]") -> BoardTransition | None:
    if not can_proceed(ticket.reconcile_unmerged) or not live_rows.filter(ticket=ticket).exists():
        return None
    if dry_run:
        return planned(ticket, Ticket.State.PR_OPENED, BoardAction.REOPENED_UNMERGED, _REASON)
    from_state = ticket.state
    ticket.reconcile_unmerged()
    ticket.save()
    return BoardTransition(
        ticket_id=int(ticket.pk),
        issue_url=ticket.issue_url,
        from_state=from_state,
        to_state=ticket.state,
        action=BoardAction.REOPENED_UNMERGED,
        reason=_REASON,
        applied=True,
    )
