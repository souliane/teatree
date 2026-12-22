"""Detect tickets whose upstream issue indicates all work is complete.

Walks tickets in post-ship states (``pr_opened``, ``review_requested``, ``merged``)
and checks whether the upstream issue/ticket is done via the overlay's
``is_issue_done()`` hook.  This covers the gap where ``MyPrsScanner``
only sees open PRs and ``TicketDispositionScanner`` only covers pre-PR
states — leaving post-ship tickets stuck forever when the issue is
closed externally (e.g. auto-closed by a merge, or label-advanced by CI).

Emits ``ticket.completion_detected`` signals for mechanical dispatch:
the dispatcher transitions the ticket through the remaining FSM states
(``mark_merged`` → ``retrospect`` → ``mark_delivered``) without agent
involvement.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, cast

from django.apps import apps

from teatree.backends.issue_reads import issue_is_done
from teatree.backends.loader import CodeHostsByRepo
from teatree.core.models import PullRequest
from teatree.core.overlay import OverlayBase
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.scan_deadline import scan_deadline_near

if TYPE_CHECKING:
    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)


def _has_draft_prs(ticket: "Ticket") -> bool:
    """A draft in the ``extra['prs']`` cache counts only while its ``PullRequest`` row, which wins, is live."""
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    prs = extra.get("prs", {})
    if not isinstance(prs, dict):
        return False
    drafts = {
        url
        for url, pr in prs.items()
        if isinstance(pr, dict) and pr.get("draft") and pr.get("state") not in PullRequest.SETTLED_STATES
    }
    if not drafts:
        return False
    recorded = PullRequest.objects.filter(url__in=drafts)
    settled = set(recorded.values_list("url", flat=True)) - set(recorded.live().values_list("url", flat=True))
    return bool(drafts - settled)


@dataclass(slots=True)
class TicketCompletionScanner:
    """Yield ``ticket.completion_detected`` for post-ship tickets whose issue is done."""

    overlay: OverlayBase
    overlay_name: str = ""
    #: One forge read per ticket outlasts the shared 60 s; it leaves a minute of the tickets tick's 240 s for acting.
    scan_deadline_seconds: ClassVar[float] = 180.0
    name: str = "ticket_completion"

    def scan(self) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        hosts = CodeHostsByRepo(self.overlay)
        for ticket in self._candidate_tickets():
            if scan_deadline_near():
                logger.warning(
                    "ticket_completion: the scan deadline left ticket %s and the later ones unread this pass",
                    ticket.pk,
                )
                break
            try:
                if _has_draft_prs(ticket):
                    signals.append(
                        ScanSignal(
                            kind="ticket.reopen_needed",
                            summary=f"Ticket {ticket.ticket_number} — draft PRs exist, reopening",
                            payload={
                                "ticket_id": ticket.pk,
                                "ticket_state": ticket.state,
                                "issue_url": ticket.issue_url,
                            },
                        ),
                    )
                    continue

                if issue_is_done(self.overlay, ticket.issue_url, hosts):
                    signals.append(
                        ScanSignal(
                            kind="ticket.completion_detected",
                            summary=f"Ticket {ticket.ticket_number} — issue done upstream",
                            payload={
                                "ticket_id": ticket.pk,
                                "ticket_state": ticket.state,
                                "issue_url": ticket.issue_url,
                            },
                        ),
                    )
            except Exception:
                logger.exception("TicketCompletionScanner failed on ticket %s", ticket.pk)
                continue
        return signals

    def _candidate_tickets(self) -> Iterable["Ticket"]:
        ticket_model = cast("type[Ticket]", apps.get_model("core", "Ticket"))
        qs = ticket_model.objects.filter(state__in=ticket_model.completable_states()).exclude(issue_url="")
        if self.overlay_name:
            qs = qs.filter(overlay=self.overlay_name)
        return qs.only("id", "issue_url", "state", "overlay")
