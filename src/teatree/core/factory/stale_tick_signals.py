"""One warning per cadence-ticked loop lease that has overrun its own cadence."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, cast

from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.loop_lease_manager import T3_MASTER_SLOT, is_per_loop_owner_slot, is_per_loop_tick_mutex
from teatree.core.models.known_issue import KnownIssue
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from teatree.core.models.loop_lease import LoopLease

logger = logging.getLogger(__name__)


# A held loop lease that has not re-acquired within this multiple of its cadence
# has missed enough ticks to count as stale (spec: "overrun > 2x cadence").
_TICK_OVERRUN_MULTIPLE = 2


def _lease_reference_seconds(name: str) -> int:
    """Seconds a live lease may age before it counts as stale — its OWN cadence/TTL.

    Mirrors the display resolver
    :func:`teatree.loop.statusline_loops._cadence_for_loop`: each infra loop ticks
    on its own schedule, so a single flat cadence over-reports. A reactive slot
    resolves its env cadence; a per-loop owner lease (``loop:<name>``) uses the
    pid-anchored claim TTL it was granted under; everything else (the bare
    ``loop-tick`` mutex, an unknown or newly-added loop) falls back to the
    ``loop-tick`` cadence, so a new loop surfaces without a change here.
    """
    from teatree.config import LOOP_CADENCE_SECONDS
    from teatree.loop.loop_cadences import (
        drain_cadence_seconds,
        loop_owner_ttl_seconds,
        self_improve_cadence_seconds,
        slack_answer_cadence_seconds,
    )

    if name == "loop-self-improve":
        return self_improve_cadence_seconds()
    if name == "loop-slack-answer":
        return slack_answer_cadence_seconds()
    if name == "loop-drain-queue":
        return drain_cadence_seconds()
    if is_per_loop_owner_slot(name):
        return loop_owner_ttl_seconds()
    return LOOP_CADENCE_SECONDS


def stale_tick_signals() -> SignalCollection:
    """One warning per cadence-ticked loop lease that has overrun its OWN cadence.

    A held :class:`~teatree.core.models.loop_lease.LoopLease` whose last acquire
    is older than :data:`_TICK_OVERRUN_MULTIPLE` x the loop's OWN cadence/TTL
    (:func:`_lease_reference_seconds`) has not ticked in too long — the loop is
    wedged even though the lease is still nominally live.

    Two leases are excluded, mirroring the display's
    :func:`teatree.loop.statusline_loops._live_lease_chunks`:

    *   ``t3-master`` is a pid-anchored session-ownership token, deliberately
        NOT re-acquired while its owner is BUSY (busy != dead).
        During a routine multi-minute busy window its ``acquired_at``
        legitimately ages past any tick cutoff, so judging it as a tick would
        spuriously redden the health chip on a healthy factory.
    *   the transient per-loop tick mutex ``loop-tick:<name>`` is a
        concurrency lock held only for the beat, never a user-facing loop.

    Fail-open, naming itself ``unread`` so a lease table it could not query is
    never read as "no loop is wedged".
    """
    try:
        from django.apps import apps

        now = timezone.now()
        lease_model = cast("type[LoopLease]", apps.get_model("core", "LoopLease"))
        rows = lease_model.objects.filter(
            lease_expires_at__gt=now,
            acquired_at__isnull=False,
        ).only("name", "acquired_at")
        stale = [
            row
            for row in rows
            if row.name != T3_MASTER_SLOT
            and not is_per_loop_tick_mutex(row.name)
            and row.acquired_at is not None
            and row.acquired_at < now - timedelta(seconds=_TICK_OVERRUN_MULTIPLE * _lease_reference_seconds(row.name))
        ]
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-stale-tick", "stale-tick health read failed — skipped", exc_info=True)
        return SignalCollection(unread=("stale_tick_signals",))
    return SignalCollection(
        tuple(
            HealthSignal(
                fingerprint=f"stale-tick:{row.name}",
                severity=KnownIssue.Severity.WARNING,
                kind="stale_tick",
                summary=f"loop {row.name} has not ticked in over {_TICK_OVERRUN_MULTIPLE}x its cadence",
            )
            for row in stale
        )
    )
