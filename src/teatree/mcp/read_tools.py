"""The core read tools of the teatree MCP server: each crosses into the ORM through ``sync_to_async``."""

from collections.abc import Awaitable, Callable
from typing import Any

from asgiref.sync import sync_to_async

from teatree.core.factory.factory_score import FactoryScoreDict
from teatree.core.factory.factory_signals import FactorySignalsReportDict
from teatree.core.factory_figures import FactoryFiguresJson, read_factory_figures
from teatree.core.intake.forge_ingest_metrics import ForgeIngestMetrics, ForgeIngestMetricsDict
from teatree.mcp import factory_reports, introspection, search


async def _ticket_list(
    *,
    overlay: str | None = None,
    state: str | None = None,
    in_flight: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List tickets by lifecycle state — the mirror of ``t3 <overlay> ticket list``.

    Filter by ``state`` (the stage agents call the "phase"), scope to an
    ``overlay``, or set ``in_flight=true`` for the not-yet-delivered set. For
    free-text / kind / role search use ``ticket_search``; for one ticket's full
    detail use ``ticket_get``.
    """
    return await sync_to_async(search.ticket_list, thread_sensitive=True)(
        overlay=overlay,
        state=state,
        in_flight=in_flight,
        limit=limit,
    )


async def _ticket_get(ticket: str) -> dict[str, Any]:
    """One ticket's full detail by pk, issue number, URL, or repo key.

    Returns the base ticket fields plus ``visited_phases`` (the union of
    lifecycle phases recorded across the ticket's sessions). An empty object
    means the reference did not resolve.
    """
    return await sync_to_async(search.ticket_get, thread_sensitive=True)(ticket=ticket)


async def _worktree_status(
    *,
    ticket: str | None = None,
    overlay: str | None = None,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """Worktrees for a ticket, or an overlay's worktrees when no ticket is given.

    ``ticket`` accepts a pk, a bare issue number, or a full issue URL. Without a
    ticket, ``active_only`` (default) lists the overlay's in-flight worktrees.
    Returns each worktree's FSM state, branch, db name, and on-disk staleness.
    """
    return await sync_to_async(search.worktree_status, thread_sensitive=True)(
        ticket=ticket,
        overlay=overlay,
        active_only=active_only,
    )


async def _pr_for_ticket(ticket: str) -> list[dict[str, Any]]:
    """Pull requests recorded for a ticket (pk, issue number, or issue URL).

    Returns a list because a multi-repo ticket can carry several PRs.
    """
    return await sync_to_async(search.pr_for_ticket, thread_sensitive=True)(ticket=ticket)


async def _loop_stats(*, overlay: str | None = None) -> dict[str, Any]:
    """Autonomous-loop task counts by status, plus the dead-letter total.

    ``tasks`` counts pending / claimed / completed / failed tasks (optionally
    scoped to ``overlay``); ``dead_letter`` is the global count of reply
    dispatches that exhausted their retries.
    """
    return await sync_to_async(search.loop_stats, thread_sensitive=True)(overlay=overlay)


async def _factory_figures() -> FactoryFiguresJson:
    """The factory's seats, queue, memory, disk and load as the worker last published them.

    Every figure is null with its reason under ``unread`` when it cannot be read; a reading older than two minutes
    is null on every figure, with ``measured_at`` kept so the caller can say how old it is.
    """
    return await sync_to_async(read_factory_figures, thread_sensitive=True)()


async def _telemetry_rows(*, stream: str, ticket_id: int | None = None, hours: int = 24) -> dict[str, Any]:
    """The factory's OpenTelemetry rows of one stream over the last ``hours`` (at most seven days).

    ``stream`` is ``admission``, ``decision``, ``factory``, ``gate``, ``lifecycle`` or ``skill``, or ``firings`` for the
    unresolved self-improve firings. ``ticket_id`` filters ``lifecycle`` and ``skill`` and is refused on the
    others. ``complete`` false with a ``reason`` means the read was damaged or refused; the rows are then partial.
    """
    return await sync_to_async(search.telemetry_rows, thread_sensitive=True)(
        stream=stream, ticket_id=ticket_id, hours=hours
    )


async def _factory_signals(*, overlay: str | None = None, window_days: int = 28) -> FactorySignalsReportDict:
    """Derived-on-read factory quality/velocity signals over the trailing window.

    Returns the signals (first-try-green, defect-escape, review-catch,
    merge-latency, PR start-to-merged, repair-burn) with fail-loud statuses (``ok`` /
    ``insufficient_data`` / ``instrumentation_gap``), each signal's red-floor
    trip, and the top-level verdict (``ok`` / ``regressing`` / ``red``). Scope to
    an overlay with ``overlay``; widen the window with ``window_days``.
    """
    return await sync_to_async(factory_reports.factory_signals, thread_sensitive=True)(
        overlay=overlay,
        window_days=window_days,
    )


async def _factory_score(*, overlay: str | None = None, window_days: int = 28) -> FactoryScoreDict:
    """The recipe-weighted factory score over the trailing window (read-only).

    Returns the aggregate (``None`` when untrustworthy), the ``ok`` / ``regressing``
    / ``red`` verdict, coverage vs the recipe floor, the recipe provenance
    (``recipe_sha`` + ``recipe_approved``), the snapshot deltas, and the per-signal
    contributions. Scope to an overlay with ``overlay``; widen with ``window_days``.
    """
    return await sync_to_async(factory_reports.factory_score, thread_sensitive=True)(
        overlay=overlay,
        window_days=window_days,
    )


async def _incoming_event_recent(
    *,
    limit: int = 20,
    source: str | None = None,
    unprocessed_only: bool = False,
) -> list[dict[str, Any]]:
    """The most recent inbound platform events, newest first.

    ``source`` filters to one platform (slack / gitlab / notion / ci).
    Set ``unprocessed_only=true`` to list only events the dispatcher has not yet
    handled.
    """
    return await sync_to_async(search.incoming_event_recent, thread_sensitive=True)(
        limit=limit,
        source=source,
        unprocessed_only=unprocessed_only,
    )


async def _forge_ingest_metrics() -> ForgeIngestMetricsDict:
    """GitLab intake: delivery counters, pending age, processing latency, dead letters and transport per pair.

    Read-only. ``transports`` lists, for each (repo_key, event_name) seen in the last 7 days, whether a
    signed webhook delivery covers it (``webhook``) or the poll does (``polling``).
    """
    return await sync_to_async(lambda: ForgeIngestMetrics.read().to_dict(), thread_sensitive=True)()


async def _task_list(
    *,
    overlay: str | None = None,
    status: str | None = None,
    phase: str | None = None,
    ticket: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The autonomous loop's task queue — the mirror of ``t3 <overlay> tasks list``.

    ``status`` filters to one status (pending / claimed / completed / failed).
    ``phase`` matches any spelling of a phase (short verb or gerund). ``ticket``
    narrows to one ticket (pk / issue number / URL). ``overlay`` scopes the
    queue. Returns each task's phase, status, target, subject, and claim, newest
    first.
    """
    return await sync_to_async(search.task_list, thread_sensitive=True)(
        overlay=overlay,
        status=status,
        phase=phase,
        ticket=ticket,
        limit=limit,
    )


async def _question_list(*, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """Pending owner questions — the backlog awaiting the user's answer.

    Owner-audience rows only: the internal rows ``question_answer`` can settle are not listed
    here (``t3 <overlay> questions list`` shows them). Returns each pending question's id,
    decision, owner-only flag, text, raw options, originating session, and Slack destination,
    oldest first. Page with ``offset``.
    """
    return await sync_to_async(introspection.question_list, thread_sensitive=True)(limit=limit, offset=offset)


async def _config_setting_get(key: str, *, overlay: str | None = None) -> dict[str, Any]:
    """A config setting's effective value, its source (db vs file/env), and scope.

    ``key`` is the setting name (e.g. ``active_loop_schedule``, ``review_auto_daily_cap``).
    ``overlay`` reads that overlay's scope; omitted reads the global scope. An
    unknown key is reported ``known=false`` rather than raising.
    """
    return await sync_to_async(introspection.config_setting_get, thread_sensitive=True)(key=key, overlay=overlay)


async def _gate_status() -> dict[str, Any]:
    """The review-gate and raw-merge gate state — the merge-governing gates at a glance.

    ``review_gate`` reports that a human approval is required for every merge; ``raw_merge_gate`` reports whether
    raw ``gh``/``glab`` merges are blocked.
    """
    return await sync_to_async(introspection.gate_status, thread_sensitive=True)()


async def _command_search(query: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """Which `t3` CLI leaf command to run for a task — the discoverability read.

    Given a natural-language ``query`` returns the matching `t3` leaf commands,
    each with the full ``path``, a one-line ``summary``, and ``emits_json``
    (whether it exposes a ``--json`` / ``--format`` output to parse). Use this
    when unsure which command exists instead of guessing a subcommand.
    """
    return await sync_to_async(introspection.command_search, thread_sensitive=True)(query=query, limit=limit)


READ_TOOLS: dict[str, Callable[..., Awaitable[Any]]] = {
    "command_search": _command_search,
    "ticket_get": _ticket_get,
    "ticket_list": _ticket_list,
    "worktree_status": _worktree_status,
    "pr_for_ticket": _pr_for_ticket,
    "task_list": _task_list,
    "question_list": _question_list,
    "factory_figures": _factory_figures,
    "loop_stats": _loop_stats,
    "incoming_event_recent": _incoming_event_recent,
    "forge_ingest_metrics": _forge_ingest_metrics,
    "config_setting_get": _config_setting_get,
    "gate_status": _gate_status,
    "factory_signals": _factory_signals,
    "factory_score": _factory_score,
    "telemetry_rows": _telemetry_rows,
}
