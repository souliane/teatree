"""Health rows for agent routes: the routes dispatch is skipping, and the routes failing a phase again."""

from datetime import datetime, timedelta

from django.db import DatabaseError
from django.db.models import Count
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.modelkit.task_failure_taxonomy import NON_REPAIR_KINDS, FailureKind
from teatree.core.models import AgentRouteAvailability, TaskAttempt
from teatree.utils.command_redaction import scrub

ROUTE_FAILURE_WINDOW = timedelta(hours=24)
_REPEATED = 2
_REASON_CHARS = 160
#: A run killed from outside, cancelled, superseded or left behind by a moved plan is no fault of its route.
_NOT_THE_ROUTE = frozenset({*NON_REPAIR_KINDS, FailureKind.INTERRUPTED})
_HELD = "agent-routes-held"
_FAILING = "agent-route-failures"


def _route(harness: str, provider: str, model: str) -> str:
    return f"{harness}/{model}" + (f" ({provider})" if provider else "")


def _shown_reason(reason: str) -> str:
    return " ".join(scrub(reason).split())[:_REASON_CHARS]


def _held_lines(now: datetime) -> list[str]:
    return [
        f"{_route(row.harness, row.provider, row.model)} for {row.phase or 'every phase'} until "
        f"{row.retry_at:%Y-%m-%d %H:%M} UTC: {_shown_reason(row.unavailable_reason)}"
        for row in AgentRouteAvailability.objects.held(now)
    ]


def _failure_lines(now: datetime) -> list[str]:
    rows = (
        TaskAttempt.objects.filter(ended_at__gte=now - ROUTE_FAILURE_WINDOW, outcome__in=TaskAttempt.FAILED_OUTCOMES)
        .exclude(selected_harness="")
        .exclude(failure_kind__in=_NOT_THE_ROUTE)
        .values("selected_harness", "selected_provider", "selected_model", "task__phase", "failure_kind")
        .annotate(failures=Count("pk"))
        .filter(failures__gte=_REPEATED)
        .order_by("-failures", "selected_harness", "selected_model", "task__phase", "failure_kind")
    )
    return [
        f"{_route(str(row['selected_harness']), str(row['selected_provider']), str(row['selected_model']))} "
        f"failed {row['task__phase']} {row['failures']} times: {FailureKind(row['failure_kind']).label}"
        for row in rows
    ]


def route_health_signals() -> SignalCollection:
    now = timezone.now()
    try:
        held, failing = _held_lines(now), _failure_lines(now)
    except DatabaseError:
        return SignalCollection(unread=("route_health_signals",))
    hours = int(ROUTE_FAILURE_WINDOW.total_seconds() // 3600)
    rows = (
        (_HELD, "dispatch skips these routes for now", held),
        (_FAILING, f"routes failing again in the last {hours}h", failing),
    )
    return SignalCollection(
        tuple(
            HealthSignal(
                fingerprint=fingerprint, severity="warning", kind="agent_route", summary=f"{lead}: {'; '.join(lines)}"
            )
            for fingerprint, lead, lines in rows
            if lines
        )
    )
