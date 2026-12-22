"""A dispatch whose every route candidate is held parks until the earliest one can retry, naming the refused account."""

import logging
from collections.abc import Sequence
from operator import itemgetter
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.agents.usage_window import ParkOptions, _consecutive_parks, _future_park_instant, record_park
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, TaskAttempt
from teatree.llm.anthropic_limits import classify_limit, window_horizon

if TYPE_CHECKING:
    from teatree.agents.harness_registry import HarnessRejection

logger = logging.getLogger(__name__)

#: A hold that re-arms on every wake (a sticky auth failure) must not park forever.
_MAX_CONSECUTIVE_ROUTE_HOLD_PARKS = 2
_ROUTE_HOLD_PARK = f"{LIMIT_PARKED_PREFIX}route hold"
_ROUTE_WINDOW_PARK = f"{LIMIT_PARKED_PREFIX}route window"


def park_on_timed_rejections(task: Task, rejected: Sequence["HarnessRejection"]) -> TaskAttempt | None:
    """Park until the earliest rejected route candidate can retry; ``None`` when every rejection is permanent."""
    capped = _consecutive_parks(task, _ROUTE_HOLD_PARK) >= _MAX_CONSECUTIVE_ROUTE_HOLD_PARKS
    timed = [
        (rejection.retry_at, rejection, _time_bounded_usage_hold(rejection))
        for rejection in rejected
        if rejection.retry_at is not None
    ]
    if capped:
        timed = [(retry_at, rejection, window) for retry_at, rejection, window in timed if not rejection.held or window]
    if not timed:
        return None
    retry_at, first, window = min(timed, key=itemgetter(0))
    not_before = _future_park_instant(retry_at, timezone.now())
    kind = _ROUTE_WINDOW_PARK if window or not first.held else _ROUTE_HOLD_PARK
    reason = f"{kind} until {not_before.isoformat()}; route candidates: " + "; ".join(map(str, rejected))
    logger.warning("Task %s parked: %s", task.pk, reason)
    options = ParkOptions(account=_refused_by(task, first))
    return record_park(task, reason=reason, not_before=not_before, options=options)


def _refused_by(task: Task, rejection: "HarnessRejection") -> str:
    """The account of the task's latest run the held candidate's refusal came from; empty when none signed it."""
    return (
        task.attempts.effective()
        .exclude(account="")
        .filter(error__contains=rejection.reason)
        .order_by("-pk")
        .values_list("account", flat=True)
        .first()
        or ""
    )


def _time_bounded_usage_hold(rejection: "HarnessRejection") -> bool:
    if not rejection.held:
        return False
    match = classify_limit(rejection.reason)
    return match is not None and window_horizon(match.cause) is not None
