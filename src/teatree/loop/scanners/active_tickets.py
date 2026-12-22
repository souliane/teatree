"""Surface FSM state for tickets in non-terminal states.

Emits one ``ticket.active`` signal per ticket with a state between
``not_started`` and ``retro_recorded`` (inclusive), excluding ``delivered``
and ``ignored``.  The statusline uses these to show at-a-glance
lifecycle progress grouped by overlay.

The signal's ``title`` prefers ``ticket.short_description`` (the
AI-generated terminal-friendly summary) over the cached tracker title
in ``extra["issue_title"]``. Blank ``short_description`` falls back to
the cached title — no behaviour change for un-described tickets. A
ticket whose source tracker reports 404 (``extra["tracker_404"]``)
emits ``issue_url=""`` so the renderer drops the clickable wrap and
prints a bare ``#N`` instead of an unreachable link.
``short_description`` is generated lazily: when a ticket has a
non-blank ``extra["issue_title"]`` but blank ``short_description``,
the scanner enqueues a ``Task(phase="short_describe")``. The actual
LLM call lives in the worker — no synchronous LLM in scan().

Shared phase admission deduplicates in-flight work. A terminal task leaves the
summary eligible while the description is missing and the attempt budget remains.
"""

import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from django.apps import apps

from teatree.core.modelkit.due_date import due_now_q
from teatree.core.modelkit.phases import SHORT_DESCRIBE_PHASE
from teatree.core.models.ticket_evidence import phase_attempt_count
from teatree.loop.scanners.base import ScanSignal

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.core.models import Ticket

#: How many ``short_describe`` tasks this scanner may enqueue for one ticket before
#: giving up on it permanently. Three covers a transient failure of the one-shot turn
#: (timeout, backend blip); past that the write path is broken rather than unlucky,
#: because the deterministic runner is a single pass that falls back to truncating the
#: cached title, so a run that neither writes nor raises will not write on a fourth try
#: either. Giving up is safe rather than lossy — ``title`` below already falls back to
#: the cached tracker title, so a spent ticket renders exactly as it did before the
#: summariser existed. Mirrors ``IncomingEvent``'s ``MAX_INGEST_ATTEMPTS``: a module
#: constant owned by the caller, not a config setting.
SHORT_DESCRIBE_MAX_ATTEMPTS: Final[int] = 3


@dataclass(slots=True)
class ActiveTicketsScanner:
    overlay_name: str = ""
    name: str = "active_tickets"

    def scan(self) -> list[ScanSignal]:
        ticket_model = cast("type[Ticket]", apps.get_model("core", "Ticket"))
        qs = ticket_model.objects.exclude(state__in=ticket_model.in_flight_excluded_states()).order_by("id")
        if self.overlay_name:
            qs = qs.filter(overlay=self.overlay_name)
        signals: list[ScanSignal] = []
        expedited = set(qs.filter(due_now_q()).values_list("pk", flat=True))
        for ticket in qs.only("id", "state", "overlay", "issue_url", "extra", "short_description"):
            try:
                extra = ticket.extra if isinstance(ticket.extra, dict) else {}
                cached_title = extra.get("issue_title", "") if isinstance(extra, dict) else ""
                cached_title = cached_title if isinstance(cached_title, str) else ""
                title = ticket.short_description or cached_title
                # ``tracker_404`` is the last-observed-404 marker the tracker
                # client persists on the ticket extras; the renderer drops the
                # URL when set so dead permalinks don't surface.
                tracker_404 = bool(extra.get("tracker_404", False)) if isinstance(extra, dict) else False
                issue_url = "" if tracker_404 else ticket.issue_url
                if not ticket.short_description and cached_title:
                    _enqueue_short_describe(ticket)
                signals.append(
                    ScanSignal(
                        kind="ticket.active",
                        summary=f"#{ticket.ticket_number} {ticket.state}",
                        payload={
                            "ticket_id": ticket.pk,
                            "ticket_number": ticket.ticket_number,
                            "state": ticket.state,
                            "issue_url": issue_url,
                            "title": title,
                            "tracker_404": tracker_404,
                            "expedite": ticket.pk in expedited,
                        },
                    ),
                )
            except Exception:
                logger.exception("ActiveTicketsScanner failed on ticket %s", ticket.pk)
                continue
        return signals


def _enqueue_short_describe(ticket: "Ticket") -> None:
    from teatree.core.factory.phase_task_mint import mint_task
    from teatree.core.models import Session, Task, TaskMintRefusedError

    if (
        phase_attempt_count(ticket, SHORT_DESCRIBE_PHASE) >= SHORT_DESCRIBE_MAX_ATTEMPTS
        or Task.objects.filter(ticket=ticket).pending_in_phase(SHORT_DESCRIBE_PHASE).exists()
    ):
        return

    def open_session() -> Session:
        ticket.refresh_from_db(fields=["short_description"])
        if ticket.short_description:
            message = "The ticket already has a summary"
            raise TaskMintRefusedError(message)
        if not ticket.consume_phase_attempt(SHORT_DESCRIBE_PHASE, max_attempts=SHORT_DESCRIBE_MAX_ATTEMPTS):
            message = "The ticket has used all its summary attempts"
            raise TaskMintRefusedError(message)
        return Session.objects.create(ticket=ticket, agent_id="short-describe")

    candidate = Task(
        ticket=ticket,
        phase=SHORT_DESCRIBE_PHASE,
        subject=f"Summarize #{ticket.ticket_number}",
        execution_reason="Auto-scheduled short_describe — generate terminal-friendly ticket summary",
    )
    with suppress(TaskMintRefusedError):
        mint_task(candidate, open_session=open_session)
