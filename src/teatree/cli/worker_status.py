"""Worker status reports admission, stale waits and active park deadlines with their recorded causes."""

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from teatree.loop.drain import quiesce_status

if TYPE_CHECKING:
    from teatree.core.admission.headless_status import HeadlessAdmissionJson
    from teatree.core.factory.pending_waits import PendingWait, PendingWaitJson
    from teatree.core.factory_figures import FactoryFiguresJson
    from teatree.loop.drain import QuiescePayload
    from teatree.loops.loop_staleness import LoopHealth
    from teatree.utils.singleton import HolderRecord

logger = logging.getLogger(__name__)

#: A PENDING row older than this many drain ticks has outwaited the walk that should have seated it.
STALE_AFTER_DRAIN_TICKS = 3
PENDING_JSON_LIMIT = 50
PENDING_LINE_LIMIT = 10


def admission_line(health: "LoopHealth") -> str:
    """The fleet's stop condition: does the active preset admit any loop at all?"""
    verdict = health.admission
    state = "admits work" if health.fleet_admits else "admits ZERO loops — the fleet is stopped"
    return f"preset {verdict.mode!r} (source={verdict.source}) {state}"


def holder_lines(record: "HolderRecord | None") -> list[str]:
    """Where the flock holder is, and a pointer to the gate when it should not be there.

    ``worker: RUNNING`` is equally true of a singleton held from OUTSIDE the deployment:
    the flock is held and the loops genuinely do tick, driven by a process this service can never become.
    """
    from teatree.utils.singleton import DEPLOYMENT_WORKER_ROLE, current_context

    if record is None:
        return []
    lines = [f"worker holder: PID {record.pid} in {record.context.describe()}"]
    mine = current_context()
    if mine.role and record.context.role != DEPLOYMENT_WORKER_ROLE:
        lines.append(
            f"WARN  that holder is not this deployment's {DEPLOYMENT_WORKER_ROLE} service — the deployed "
            "worker cannot start while it lives. Run `t3 doctor check`."
        )
    return lines


def agent_admission_report() -> "tuple[str, HeadlessAdmissionJson | None]":
    """A failed admission read reports the unmeasured wording — it must never cost the worker report deploy.sh reads."""
    from teatree.core.agent_admission import headless_admission_status, unmeasured_refusal

    try:
        status = headless_admission_status()
    except Exception as exc:
        logger.debug("agent admission status unreadable", exc_info=True)
        first_line = next(iter(str(exc).splitlines()), "")
        return f"agent admission: {unmeasured_refusal(exc)}: {first_line}", None
    return status.line(), status.as_json()


def deploy_drain_report() -> "tuple[str, QuiescePayload | None]":
    """A failed quiesce read reports "unavailable" — it must never cost the worker report deploy.sh reads."""
    try:
        drain = quiesce_status()
    except Exception as exc:
        logger.debug("deploy drain status unreadable", exc_info=True)
        return f"deploy drain: unavailable ({type(exc).__name__})", None
    return (drain.status_line(), drain.as_json()) if drain is not None else ("", None)


def factory_figures_report() -> "tuple[str, FactoryFiguresJson | None]":
    """A failed read reports "unavailable" with null figures — it must never cost the worker report deploy.sh reads."""
    from teatree.core.factory_figures import read_factory_figures

    try:
        figures = read_factory_figures()
    except Exception as exc:
        logger.debug("factory figures unreadable", exc_info=True)
        return f"factory figures: unavailable ({type(exc).__name__})", None
    unread = ", ".join(sorted(figures["unread"]))
    return f"factory figures: {'unread: ' + unread if unread else 'read'}", figures


def _pending_lines(waits: "list[PendingWait]") -> list[str]:
    stale = sorted((wait for wait in waits if wait.stale), key=lambda wait: wait.age_minutes, reverse=True)
    lines = [
        f"STALE  TODO-{wait.task_pk} {wait.phase} ({wait.lane} lane) pending {wait.age_minutes}m: {wait.reason}"
        for wait in stale[:PENDING_LINE_LIMIT]
    ]
    if len(stale) > PENDING_LINE_LIMIT:
        lines.append(f"STALE  … and {len(stale) - PENDING_LINE_LIMIT} more stale rows")
    parked = [wait for wait in waits if wait.parked]
    lines.extend(f"PARKED  TODO-{wait.task_pk} {wait.phase}: {wait.reason}" for wait in parked[:PENDING_LINE_LIMIT])
    if len(parked) > PENDING_LINE_LIMIT:
        lines.append(f"PARKED  … and {len(parked) - PENDING_LINE_LIMIT} more parked rows")
    return lines


def pending_rows_report() -> "tuple[list[str], list[PendingWaitJson] | None]":
    """A failed read reports "unavailable" with no rows — never an empty list a caller would read as an empty queue."""
    from django.utils import timezone

    from teatree.core.agent_admission import AgentAdmission, headless_admission_status
    from teatree.core.factory.pending_waits import read_pending_waits
    from teatree.loops.timer_reconciler import DRAIN_INTERVAL_SECONDS

    try:
        verdict = headless_admission_status().verdict()
    except Exception as exc:
        logger.debug("admission verdict unreadable; listing the pending rows as unmeasured", exc_info=True)
        verdict = AgentAdmission.unmeasured(exc)
    try:
        waits = read_pending_waits(
            timezone.now(),
            verdict=verdict,
            stale_after=timedelta(seconds=STALE_AFTER_DRAIN_TICKS * DRAIN_INTERVAL_SECONDS),
        )
    except Exception as exc:
        logger.debug("pending rows unreadable", exc_info=True)
        return [f"pending rows: unavailable ({type(exc).__name__})"], None
    if not waits:
        return ["pending rows: 0"], []
    oldest = max(waits, key=lambda wait: wait.age_minutes)
    summary = f"pending rows: {len(waits)}, oldest TODO-{oldest.task_pk} {oldest.phase} {oldest.age_minutes}m"
    return [summary, *_pending_lines(waits)], [wait.as_json() for wait in waits[:PENDING_JSON_LIMIT]]
