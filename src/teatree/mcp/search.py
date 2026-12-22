"""Read-only structured-search queries over the teatree core models.

These are the synchronous query functions the MCP tools expose. Each reuses the
existing model managers (``Ticket.objects.for_overlay`` / ``in_flight`` /
``resolve``, ``Worktree.objects.active``, ``Task.objects.for_overlay``,
``IncomingEvent.objects.unprocessed``) rather than re-deriving query logic in
the protocol layer — the manager is the
single source of truth for what "in-flight" or "active" or "this overlay" means,
and the MCP surface is a thin read over it.

Every function returns already-serialized JSON-safe data so the async server
wrappers only have to cross the sync boundary once (see
:mod:`teatree.mcp.server`). They never mutate — write operations stay on the
FSM-guarded ``t3`` CLI per BLUEPRINT's orchestrator-decides / loop-executes
topology.
"""

import datetime as dt
import logging
from typing import Any, NamedTuple

from django.db.models import Q
from mcp.server.mcpserver.exceptions import ToolError

from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import (
    IncomingEvent,
    MergeVoid,
    PullRequest,
    ReplyDispatch,
    SelfImproveFiring,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.telemetry.admission import (
    checked_factory_observations,
    checked_gate_observations,
    checked_lifecycle_observations,
    checked_pressure_observations,
    checked_skill_assurance_observations,
)
from teatree.core.telemetry.decision_record import checked_decision_observations
from teatree.mcp.serializers import (
    serialize_incoming_event,
    serialize_pull_request,
    serialize_task,
    serialize_ticket,
    serialize_ticket_detail,
    serialize_worktree,
)
from teatree.url_classify import pr_ref

logger = logging.getLogger(__name__)

_DEFAULT_TICKET_LIMIT = 50
_DEFAULT_EVENT_LIMIT = 20
_DEFAULT_TASK_LIMIT = 50
_MAX_LIMIT = 200
_TELEMETRY_READERS = {
    "admission": checked_pressure_observations,
    "decision": checked_decision_observations,
    "factory": checked_factory_observations,
    "gate": checked_gate_observations,
    "lifecycle": checked_lifecycle_observations,
    "skill": checked_skill_assurance_observations,
}
_TICKET_STREAMS = frozenset({"lifecycle", "skill"})


class CappedLimit(NamedTuple):
    """The applied row cap plus whether the caller's request was clamped down.

    ``truncated`` is ``True`` when a positive request exceeded ``_MAX_LIMIT`` and was
    clamped — i.e. rows the caller explicitly asked for are being withheld (the
    ``limit=500 -> 200`` case). It stays ``False`` for an in-range request and
    for the non-positive-falls-back-to-default case (no rows were withheld there).
    """

    limit: int
    truncated: bool


def _capped_page(limit: int, default: int) -> CappedLimit:
    """Resolve the bounded row cap for a page request and report over-limit clamping.

    A non-positive request falls back to *default*; any request is clamped to
    ``_MAX_LIMIT`` so a client cannot ask the read-only server for an unbounded page.
    An over-``_MAX_LIMIT`` request is no longer clamped SILENTLY: it is reported
    via :attr:`CappedLimit.truncated` and logged, so a caller asking for more than the
    server will return is not misled into reading a short page as complete.
    """
    requested = limit if limit and limit > 0 else default
    capped = min(requested, _MAX_LIMIT)
    truncated = requested > _MAX_LIMIT
    if truncated:
        logger.warning(
            "structured-search page request for %d rows exceeds the %d-row cap; returning %d",
            requested,
            _MAX_LIMIT,
            capped,
        )
    return CappedLimit(limit=capped, truncated=truncated)


def _capped(limit: int, default: int) -> int:
    """The applied row cap for a page request (the clamped, always-bounded limit).

    Thin accessor over :func:`_capped_page` for the slice sites that only need the
    integer bound; the truncation signal lives on :func:`_capped_page`.
    """
    return _capped_page(limit, default).limit


# ast-grep-ignore: ac-django-no-complexity-suppressions
def ticket_search(  # noqa: PLR0913 — search entry-point; each kwarg is a documented, keyword-only filter, mapped 1:1 to the public MCP tool input schema, not an internal design smell.
    *,
    overlay: str | None = None,
    state: str | None = None,
    kind: str | None = None,
    role: str | None = None,
    text: str | None = None,
    in_flight: bool = False,
    limit: int = _DEFAULT_TICKET_LIMIT,
) -> list[dict[str, Any]]:
    """Tickets matching the given filters, newest first.

    ``overlay`` scopes through ``TicketManager.for_overlay`` (which also
    includes legacy empty-overlay rows). ``in_flight=True`` narrows to the
    not-yet-delivered/ignored set via ``TicketManager.in_flight``. ``text`` is a
    case-insensitive substring match across ``issue_url``, ``short_description``
    and the durable per-ticket ``context``.
    """
    queryset = Ticket.objects.in_flight(overlay) if in_flight else Ticket.objects.for_overlay(overlay)
    if state:
        queryset = queryset.filter(state=state)
    if kind:
        queryset = queryset.filter(kind=kind)
    if role:
        queryset = queryset.filter(role=role)
    if text:
        queryset = queryset.filter(
            Q(issue_url__icontains=text) | Q(short_description__icontains=text) | Q(context__icontains=text),
        )
    rows = queryset.order_by("-pk")[: _capped(limit, _DEFAULT_TICKET_LIMIT)]
    return [serialize_ticket(ticket) for ticket in rows]


def ticket_list(
    *,
    overlay: str | None = None,
    state: str | None = None,
    in_flight: bool = False,
    limit: int = _DEFAULT_TICKET_LIMIT,
) -> list[dict[str, Any]]:
    """The MCP mirror of ``t3 <overlay> ticket list`` — enumerate tickets by state.

    The list counterpart to the free-text ``ticket_search``: filter by lifecycle
    ``state`` (the stage an agent means by "phase"), scope to an ``overlay``, and
    set ``in_flight=True`` for the not-yet-delivered/ignored set. Delegates to
    ``ticket_search`` (kind / role / free-text refinements live there). For one
    ticket's full detail (including its visited-phase ledger) use ``ticket_get``.
    """
    return ticket_search(overlay=overlay, state=state, in_flight=in_flight, limit=limit)


def ticket_get(*, ticket: str) -> dict[str, Any]:
    """One ticket's full detail, resolved by pk, issue number, URL, or repo key.

    Resolves through ``TicketManager.resolve`` and returns the base ticket fields
    plus ``visited_phases`` (the union of lifecycle phases recorded across the
    ticket's sessions). An unresolvable reference returns an empty dict rather
    than raising, so the long-running server never crashes on a bad argument.
    """
    try:
        resolved = Ticket.objects.resolve(ticket)
    except Ticket.DoesNotExist:
        return {}
    return serialize_ticket_detail(resolved)


def worktree_status(
    *,
    ticket: str | None = None,
    overlay: str | None = None,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """Worktrees for a ticket, or the overlay's worktrees when no ticket is given.

    ``ticket`` is resolved through the canonical ``TicketManager.resolve`` (pk,
    bare issue number, or full issue URL); an unresolvable reference returns an
    empty list rather than raising, so the long-running server never crashes on
    a bad argument. Without a ticket, ``active_only`` (default) lists the
    overlay's in-flight worktrees via ``WorktreeManager.active``.
    """
    if ticket:
        try:
            resolved = Ticket.objects.resolve(ticket)
        except Ticket.DoesNotExist:
            return []
        queryset = Worktree.objects.for_ticket(resolved)
    elif active_only:
        queryset = Worktree.objects.active(overlay)
    else:
        queryset = Worktree.objects.for_overlay(overlay)
    rows = queryset.select_related("ticket").order_by("-pk")
    return [serialize_worktree(worktree) for worktree in rows]


def pr_for_ticket(*, ticket: str) -> list[dict[str, Any]]:
    """Open/merged pull requests recorded for a ticket (newest first).

    A ticket can carry several PRs (one per repo in a multi-repo ticket), so
    this returns a list. An unresolvable ``ticket`` reference returns an empty
    list.
    """
    try:
        resolved = Ticket.objects.resolve(ticket)
    except Ticket.DoesNotExist:
        return []
    rows = PullRequest.objects.filter(ticket=resolved).order_by("-pk")
    voided = MergeVoid.objects.voided_refs()
    return [serialize_pull_request(row, merge_void=voided.void_for(pr_ref(row.url))) for row in rows]


def loop_stats(*, overlay: str | None = None) -> dict[str, Any]:
    """Task-status counts for the autonomous loop, plus the dead-letter total.

    ``tasks`` is a count per ``Task.Status`` (pending / claimed / completed /
    failed) — the loop's work queue at a glance. ``overlay`` scopes the tasks
    through ``TaskQuerySet.for_overlay`` — the same overlay clause the loop's
    own claim path uses (spanning the ticket and session relations, legacy
    empty-overlay rows included). ``dead_letter`` is the global count of reply
    dispatches that exhausted their retries — a system-health signal that is
    not overlay-scoped (the inbound event it answers carries no overlay).
    """
    counts = Task.objects.for_overlay(overlay).status_counts()
    dead_letter = ReplyDispatch.objects.filter(status=ReplyDispatch.Status.DEAD_LETTER).count()
    return {"overlay": overlay or "", "tasks": counts, "dead_letter": dead_letter}


def telemetry_rows(*, stream: str, ticket_id: int | None = None, hours: int = 24) -> dict[str, Any]:
    """The factory's OpenTelemetry rows of one *stream* over the last *hours*, newest ``_MAX_LIMIT`` at most.

    *stream* is ``admission``, ``decision``, ``factory``, ``gate``, ``lifecycle`` or ``skill`` (the local files, up to
    seven days back) or ``firings`` (the unresolved self-improve firings). ``ticket_id`` filters the two streams
    that carry one and is refused on the rest. ``complete`` is false, with the ``reason``, when a file was missing,
    damaged, bounded or the window refused: the valid rows are still returned, and an empty list never stands for
    an unread file.
    """
    if stream != "firings" and stream not in _TELEMETRY_READERS:
        msg = f"unknown stream {stream!r}; choose one of {sorted([*_TELEMETRY_READERS, 'firings'])}"
        raise ToolError(msg)
    if ticket_id is not None and stream not in _TICKET_STREAMS:
        msg = f"stream {stream!r} has no ticket_id to filter on; ticket streams are {sorted(_TICKET_STREAMS)}"
        raise ToolError(msg)
    if stream == "firings":
        open_firings = SelfImproveFiring.objects.filter(resolved_at__isnull=True).order_by("-last_fired_at")
        rows = [
            {
                "detector": firing.detector,
                "dedup_key": firing.dedup_key,
                "severity": firing.severity,
                "first_fired_at": firing.first_fired_at.isoformat(),
                "last_fired_at": firing.last_fired_at.isoformat(),
                "last_action": firing.last_action,
                "action_count": firing.action_count,
                "repair_ticket_id": firing.ticket_id,
                "payload": firing.payload,
            }
            for firing in open_firings[:_MAX_LIMIT]
        ]
        return {"stream": stream, "rows": rows, "complete": True, "reason": None}
    read = _TELEMETRY_READERS[stream](window=dt.timedelta(hours=hours))
    rows = [row for row in read.rows if ticket_id is None or row["ticket_id"] == ticket_id]
    return {"stream": stream, "rows": rows[-_MAX_LIMIT:], "complete": read.complete, "reason": read.reason}


def incoming_event_recent(
    *,
    limit: int = _DEFAULT_EVENT_LIMIT,
    source: str | None = None,
    unprocessed_only: bool = False,
) -> list[dict[str, Any]]:
    """The most recent inbound platform events, newest first.

    ``source`` filters to one platform (``slack`` / ``gitlab`` / ``notion`` /
    ``ci``). ``unprocessed_only`` narrows to events the dispatcher
    has not yet handled via ``IncomingEventManager.unprocessed``.
    """
    queryset = IncomingEvent.objects.unprocessed() if unprocessed_only else IncomingEvent.objects.all()
    if source:
        queryset = queryset.filter(source=source)
    rows = queryset.order_by("-received_at", "-pk")[: _capped(limit, _DEFAULT_EVENT_LIMIT)]
    return [serialize_incoming_event(event) for event in rows]


def task_list(
    *,
    overlay: str | None = None,
    status: str | None = None,
    phase: str | None = None,
    ticket: str | None = None,
    limit: int = _DEFAULT_TASK_LIMIT,
) -> list[dict[str, Any]]:
    """The autonomous loop's task queue, newest first — the MCP mirror of ``tasks list``.

    ``status`` filters to one ``Task.Status`` (pending / claimed / completed /
    failed). ``phase`` matches any accepted spelling of a phase (short verb or
    gerund, via ``phase_spellings``). ``overlay`` scopes through
    ``TaskManager.for_overlay`` (spanning the ticket and session relations,
    legacy empty-overlay rows included). ``ticket`` narrows to one ticket
    (resolved through ``TicketManager.resolve``); an unresolvable reference
    returns an empty list rather than raising.
    """
    queryset = Task.objects.for_overlay(overlay)
    if ticket:
        try:
            resolved = Ticket.objects.resolve(ticket)
        except Ticket.DoesNotExist:
            return []
        queryset = queryset.filter(ticket=resolved)
    if status:
        queryset = queryset.filter(status=status)
    if phase:
        queryset = queryset.filter(phase__in=phase_spellings(phase))
    rows = queryset.select_related("ticket").order_by("-pk")[: _capped(limit, _DEFAULT_TASK_LIMIT)]
    return [serialize_task(task) for task in rows]
