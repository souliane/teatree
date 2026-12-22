"""Per-session phase-ledger retirement — the workstream-boundary reset.

Split out of the (module-LOC-capped) ``Ticket`` model so the god-model sheds a
self-contained helper. ``Ticket.reopen()`` is the explicit workstream boundary;
it retires the prior workstream's phase attestations so the next workstream
re-earns them from scratch (the sanctioned ``lifecycle clear-ledger --confirm``
performs the same reset), and records the merged PRs it reopened over.
"""

from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.models.carrier_freeze import carried_by_url
from teatree.core.models.pull_request import PullRequest

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.ticket import Ticket

_REOPENED_OVER = "reopened_over_pr_urls"


def retire_phase_ledger(ticket: "Ticket") -> None:
    """Retire every session's phase ledger for *ticket*.

    Mirrors ``lifecycle clear-ledger --confirm``: a per-session reset of
    ``visited_phases`` and ``phase_visits`` so
    the next workstream re-earns its attestations. Wrapped in
    ``transaction.atomic`` so ``select_for_update`` works even when the FSM caller
    (the loop ``reopen_ticket`` mechanical path) has no surrounding transaction.
    """
    with transaction.atomic():
        for session in ticket.sessions.select_for_update().all():  # type: ignore[attr-defined]  # Django reverse FK
            session.visited_phases = []
            session.phase_visits = {}
            session.save(update_fields=["visited_phases", "phase_visits"])


def stamp_reopened_over(ticket: "Ticket") -> None:
    """Record the merged PRs a reopen covers and the PR carrying the ticket; a PR row has no merge time."""
    urls = list(_merged_rows(ticket).values_list("url", flat=True))
    if carrier := carried_by_url(ticket):
        urls.append(carrier)
    ticket.extra = {**(ticket.extra or {}), _REOPENED_OVER: urls}


def was_reopened_over_url(ticket: "Ticket", url: str) -> bool:
    return url in ((ticket.extra or {}).get(_REOPENED_OVER) or [])


def was_reopened_over(ticket: "Ticket", pr_key: str) -> bool:
    slug, separator, iid = pr_key.rpartition("#")
    urls = (ticket.extra or {}).get(_REOPENED_OVER)
    return (
        bool(separator and slug and iid and isinstance(urls, list))
        and _merged_rows(ticket).filter(repo__iexact=slug, iid=iid, url__in=urls).exists()
    )


def all_merges_reopened_over(ticket: "Ticket") -> bool:
    reopened_over = (ticket.extra or {}).get(_REOPENED_OVER)
    return bool(reopened_over) and not _merged_rows(ticket).exclude(url__in=reopened_over).exists()


def _merged_rows(ticket: "Ticket") -> "QuerySet[PullRequest]":
    return PullRequest.objects.filter(ticket=ticket, state=PullRequest.State.MERGED)
