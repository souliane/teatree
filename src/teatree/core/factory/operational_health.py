"""Operational health for the dashboard, status line and health command.

Reconciliation records durable findings and resolves them after a complete observation.
The read-only path reports those rows without polling their sources.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from importlib import import_module
from typing import TYPE_CHECKING, cast

from django.db import DatabaseError, connection
from django.db.models import Max
from django.utils import timezone

from teatree.config.control_storage import read_control_database_health
from teatree.core.cleanup.reclaim_pressure import (
    DISK_CRIT_FREE_GB,
    DISK_INODE_CRIT_FREE_PERCENT,
    effective_disk_floor_gb,
    reclaim_is_stalled,
)
from teatree.core.factory.ai_credential_health import ai_credential_signals
from teatree.core.factory.coordinator_health import coordinator_signals
from teatree.core.factory.disk_target_health import disk_target_signals
from teatree.core.factory.dream_staleness import dream_candidates_aging, dream_fallen_behind, dream_queue_blocked
from teatree.core.factory.gitlab_events_health import gitlab_events_signals
from teatree.core.factory.halted_retries import halted_retry_signals, stuck_ticket_halt_signals
from teatree.core.factory.harness_provider_consistency import harness_provider_signals
from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.factory.parked_ticket_decision import parked_ticket_signals
from teatree.core.factory.pending_pr_health import pending_pr_overdue_signals
from teatree.core.factory.refused_teardown import refused_teardown_signals
from teatree.core.factory.route_health import route_health_signals
from teatree.core.factory.session_claim_health import session_claim_signals
from teatree.core.factory.stack_skill_coverage import stack_skill_coverage_signals
from teatree.core.factory.stale_tick_signals import stale_tick_signals
from teatree.core.factory.stalled_backlog import stalled_backlog_signals
from teatree.core.factory.stalled_checkout import stalled_checkout_signals
from teatree.core.factory.task_relevance_health import task_relevance_signals
from teatree.core.factory.unmirrored_owner_cards import unmirrored_owner_card_signals
from teatree.core.modelkit.task_failure_taxonomy import is_harness_fault
from teatree.core.models.dream_run_marker import STALE_THRESHOLD_HOURS
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.core.overlay_loader import get_all_overlays
from teatree.credential_inventory import CredentialIdle
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from teatree.core.models.task import Task

logger = logging.getLogger(__name__)

# Failed tasks older than this are stale audit trail, not a live health signal —
# a single old failure should not keep the chip yellow forever.
_FAILED_TASK_WINDOW = timedelta(hours=6)
# Three concurrent yellows is the red threshold (spec).
_RED_YELLOW_THRESHOLD = 3
# Consecutive harness-fault deaths that make the factory RED. Two is a coincidence a
# retry explains.
_CONSECUTIVE_CRASH_THRESHOLD = 3


class HealthStatus(StrEnum):
    """The global-health verdict, or unknown when the observation is unavailable."""

    UNKNOWN = "unknown"
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


@dataclass(frozen=True, slots=True)
class HealthReport:
    """Health at the reported measurement time. A failed refresh may still carry older recorded issues."""

    status: HealthStatus
    open_issues: tuple[KnownIssue, ...]
    measured_at: datetime | None = None
    error: str = ""

    @property
    def open_count(self) -> int:
        return len(self.open_issues)

    @property
    def automatic_status(self) -> HealthStatus:
        if self.error:
            return self.status
        return _status_from_issues(issue for issue in self.open_issues if issue.source == KnownIssue.Source.AUTO)


def _overlay_health_signals() -> SignalCollection:
    """Fold every registered overlay's ``get_health_signals()`` into one collection.

    Each overlay is queried independently and fail-open — one overlay raising
    never suppresses another's signals, so a broken overlay degrades to
    "declares nothing" rather than blanking the whole health surface. It names
    itself in ``unread`` so "declares nothing" is never read as "declares clear".
    """
    signals: list[HealthSignal] = []
    unread: list[str] = []
    for name, overlay in get_all_overlays().items():
        try:
            signals.extend(overlay.get_health_signals())
        except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
            unread.append(f"overlay:{name}")
            # A one-off miss is expected; a persistently-failing overlay health
            # read is a real fault the chip would otherwise silently drop — surface
            # it at warning, throttled so a per-tick failure is not logged every beat.
            warn_throttled(
                logger,
                f"health-overlay:{name}",
                "overlay %s get_health_signals() failed — skipped",
                name,
                exc_info=True,
            )
    return SignalCollection(tuple(signals), tuple(unread))


def _failed_task_signals() -> SignalCollection:
    """One warning summarising recently-failed tasks (spec: failed answering tasks).

    Collapses every :class:`~teatree.core.models.task.Task` that FAILED inside
    :data:`_FAILED_TASK_WINDOW` into a single count so N failures are one chip
    line, not N. Fail-open, naming itself ``unread`` on a read it could not make.
    """
    try:
        from django.apps import apps

        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        cutoff = timezone.now() - _FAILED_TASK_WINDOW
        count = task_model.objects.filter(status="failed", created_at__gte=cutoff).count()
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-failed-task", "failed-task health read failed — skipped", exc_info=True)
        return SignalCollection(unread=("_failed_task_signals",))
    if count <= 0:
        return SignalCollection()
    noun = "task" if count == 1 else "tasks"
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="failed-tasks",
                severity=KnownIssue.Severity.WARNING,
                kind="failed_tasks",
                summary=f"{count} {noun} failed in the last {int(_FAILED_TASK_WINDOW.total_seconds() // 3600)}h",
            ),
        )
    )


def _consecutive_harness_crash_signals() -> SignalCollection:
    """One CRITICAL when the last :data:`_CONSECUTIVE_CRASH_THRESHOLD` finished tasks ALL died in the harness.

    :func:`_failed_task_signals` above collapses any number of failures into a single
    WARNING, and the verdict needs three concurrent warnings to redden — so without this
    collector a factory where every dispatch crashes would stay YELLOW. A RUN of harness
    faults is not a warning: it is a factory completing nothing.

    Consecutive over TERMINAL tasks in id order, so one completion anywhere in the run
    clears it — that is what separates "the harness is down" from "some tasks fail".
    Fail-open, naming itself ``unread`` on a read it could not make.
    """
    try:
        from django.apps import apps

        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        recent = list(
            task_model.objects.filter(status__in=("completed", "failed"))
            .order_by("-pk")
            .values_list("status", "failure_kind")[:_CONSECUTIVE_CRASH_THRESHOLD],
        )
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-harness-crash", "harness-crash health read failed — skipped", exc_info=True)
        return SignalCollection(unread=("_consecutive_harness_crash_signals",))
    if len(recent) < _CONSECUTIVE_CRASH_THRESHOLD:
        return SignalCollection()
    if not all(status == "failed" and is_harness_fault(kind) for status, kind in recent):
        return SignalCollection()
    kinds = ", ".join(sorted({kind for _, kind in recent}))
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="consecutive-harness-crashes",
                severity=KnownIssue.Severity.CRITICAL,
                kind="harness_crash_run",
                summary=(
                    f"the last {_CONSECUTIVE_CRASH_THRESHOLD} finished tasks all died in the harness ({kinds}) "
                    f"— the factory is dispatching and completing nothing"
                ),
            ),
        )
    )


def _admission_pressure_signals() -> SignalCollection:
    """At most ONE signal, fingerprinted on the admission scalar's dominant cause.

    A braked factory refuses on every admission decision, so the same observation
    repeats many times an hour. Routing them through the fingerprint the registry
    already dedupes on collapses them to one row per CAUSE, with
    ``first_seen``/``last_seen`` carrying the duration — and it auto-resolves by
    construction when the pressure falls, so no operator chases a stale entry.

    Nothing is emitted below the shed band: a factory merely under load is not an
    incident, and a chip that lit up at 0.7 would be ignored by the time it mattered.
    """
    from teatree.core.admission_governor import pressure_for, read_quota_signal
    from teatree.core.admission_pressure import PressureBand

    try:
        quota = read_quota_signal()
        if CredentialIdle.read(timezone.now()) is not None:
            # Expected exhausted capacity is not a fault. Keep admission policy intact.
            quota = replace(quota, fresh=False)
        pressure = pressure_for(quota=quota)
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-admission-pressure", "admission-pressure health read failed", exc_info=True)
        return SignalCollection(unread=("_admission_pressure_signals",))
    dominant = pressure.dominant
    if dominant is None or pressure.band in {PressureBand.FULL, PressureBand.DEGRADED}:
        return SignalCollection()
    critical = pressure.band is PressureBand.HALT
    verb = "refusing every admission" if critical else "shedding expensive work"
    return SignalCollection(
        (
            HealthSignal(
                fingerprint=f"admission-pressure:{dominant.name}",
                severity=KnownIssue.Severity.CRITICAL if critical else KnownIssue.Severity.WARNING,
                kind="admission_pressure",
                summary=f"admission pressure {pressure.value:.2f} — {verb}: {dominant.detail}",
            ),
        )
    )


def _reclaim_stall_signals() -> SignalCollection:
    """One CRITICAL while the disk reclaim keeps returning nothing below the critical floor.

    A pass that reclaimed nothing and a pass that never ran read identically from
    outside. The clearing condition is the live free-space reading rather than
    the streak, so a disk that recovers by a route which also stops the pass from
    running — leaving the streak frozen — still resolves the row.
    """
    try:
        marker = ResourcePressureMarker.load()
        free_gb = marker.last_disk_free_gb
        inodes_free = marker.last_disk_inodes_free_percent
        streak = marker.zero_yield_passes
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-reclaim-stall", "reclaim-stall health read failed — skipped", exc_info=True)
        return SignalCollection(unread=("_reclaim_stall_signals",))
    crit_gb = effective_disk_floor_gb(DISK_CRIT_FREE_GB)
    if free_gb is None or not reclaim_is_stalled(
        streak=streak,
        free_gb=free_gb,
        crit_gb=crit_gb,
        inodes_free_percent=inodes_free,
        inode_crit_percent=DISK_INODE_CRIT_FREE_PERCENT,
    ):
        return SignalCollection()
    inodes = (
        f", {inodes_free:.1f}% inodes free (crit < {DISK_INODE_CRIT_FREE_PERCENT:.0f}%)"
        if inodes_free is not None
        else ""
    )
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="reclaim-stalled:disk",
                severity=KnownIssue.Severity.CRITICAL,
                kind="reclaim_stalled",
                summary=(
                    f"disk reclaim stalled — {streak} consecutive passes freed nothing "
                    f"at {free_gb:.1f} GB free (crit < {crit_gb:.0f} GB){inodes}"
                ),
            ),
        )
    )


def _dream_staleness_signals() -> SignalCollection:
    """The dream's reportable stops: a pass fallen behind and findings that cannot be queued.

    What "fallen behind" means — and why a loop the operator deliberately turned off is a
    note rather than a fault on THIS surface — is :mod:`teatree.core.factory.dream_staleness`.
    Fail-open, naming itself ``unread`` on a read it could not make.
    """
    now = timezone.now()
    try:
        behind = dream_fallen_behind(now)
        blocked = dream_queue_blocked(now)
        aging = dream_candidates_aging(now)
    except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
        warn_throttled(logger, "health-dream-staleness", "dream-staleness health read failed", exc_info=True)
        return SignalCollection(unread=("_dream_staleness_signals",))
    signals = []
    if behind is not None:
        signals.append(
            HealthSignal(
                fingerprint="dream-consolidation-stale",
                severity=KnownIssue.Severity.CRITICAL if behind.critical else KnownIssue.Severity.WARNING,
                kind="dream_staleness",
                summary=(
                    f"dream consolidation stale — no successful pass since "
                    f"{behind.last_succeeded_at.isoformat()}; schedule `t3 dream tick`"
                ),
            )
        )
    if blocked is not None:
        signals.append(
            HealthSignal(
                fingerprint="dream-queue-blocked",
                severity=KnownIssue.Severity.WARNING,
                kind="dream_queue_blocked",
                summary=(
                    f"dream-queue-blocked: {blocked.waiting} dream findings are waiting "
                    f"and cannot be queued: {blocked.reason}"
                ),
            )
        )
    if aging:
        signals.append(
            HealthSignal(
                fingerprint="dream-candidates-aging",
                severity=KnownIssue.Severity.WARNING,
                kind="dream_candidates_aging",
                summary=f"{aging} memory candidates waited {STALE_THRESHOLD_HOURS}h without being promoted or retired",
            )
        )
    return SignalCollection(tuple(signals))


def _backup_signals() -> SignalCollection:
    health = read_control_database_health(connection)
    if not health.backup_needs_attention:
        return SignalCollection()
    summary = f"The database is not backed up: {health.backup_state}. Look at the loop Database backup"
    finding = HealthSignal("control-db-backup", KnownIssue.Severity.WARNING, summary, kind="control_db_backup")
    return SignalCollection((finding,))


def _gate_settings_tamper_signals() -> SignalCollection:
    """The owner-channel check, imported on first use so the cold tick's import graph stays as it is."""
    return import_module("teatree.core.gates.gate_settings_tamper").health_signals()


# The deterministic signal collectors, run in order. Each is fail-open on its
# own so one broken read never suppresses the others; adding a new signal family
# (default-branch CI, stale 404 refs, …) is one entry here plus its collector.
_COLLECTORS = (
    session_claim_signals,
    _backup_signals,
    _overlay_health_signals,
    stale_tick_signals,
    _failed_task_signals,
    _consecutive_harness_crash_signals,
    route_health_signals,
    stalled_backlog_signals,
    parked_ticket_signals,
    stalled_checkout_signals,
    refused_teardown_signals,
    unmirrored_owner_card_signals,
    halted_retry_signals,
    stuck_ticket_halt_signals,
    _dream_staleness_signals,
    harness_provider_signals,
    _gate_settings_tamper_signals,
    _admission_pressure_signals,
    pending_pr_overdue_signals,
    _reclaim_stall_signals,
    disk_target_signals,
    stack_skill_coverage_signals,
    ai_credential_signals,
    task_relevance_signals,
    coordinator_signals,
    gitlab_events_signals,
)


def collect_signals() -> SignalCollection:
    """Run every collector, fail-open, and return the live signals plus the unread sources.

    A collector that raises still never crashes the tick — but it names itself in
    ``unread`` instead of passing for a clean read.
    """
    signals: list[HealthSignal] = []
    unread: list[str] = []
    for collector in _COLLECTORS:
        try:
            collected = collector()
        except Exception:  # noqa: BLE001 — fail-open: a broken health read must never crash the tick or blank the chip
            unread.append(collector.__name__)
            warn_throttled(
                logger,
                f"health-collector:{collector.__name__}",
                "health collector %s failed — skipped",
                collector.__name__,
                exc_info=True,
            )
            continue
        signals.extend(collected.signals)
        unread.extend(collected.unread)
    return SignalCollection(tuple(signals), tuple(unread))


def _unread_source_signals(unread: tuple[str, ...]) -> list[HealthSignal]:
    """One loud CRITICAL per source that could not be read.

    Without it the chip would render an unreadable factory as a healthy one: a suspended
    auto-resolve keeps the known issues visible, and this makes the unread source itself
    visible.
    """
    return [
        HealthSignal(
            fingerprint=f"health-collector-failed:{label}",
            severity=KnownIssue.Severity.CRITICAL,
            kind="health_collector_failed",
            summary=f"health source {label} could not be read — its signals are unknown, auto-resolve suspended",
        )
        for label in unread
    ]


def _status_from_issues(issues: Iterable[KnownIssue]) -> HealthStatus:
    """Map open issues to a verdict via the spec thresholds."""
    critical = 0
    warning = 0
    for issue in issues:
        if issue.severity == KnownIssue.Severity.CRITICAL:
            critical += 1
        elif issue.severity != KnownIssue.Severity.INFO:
            warning += 1
    if critical or warning >= _RED_YELLOW_THRESHOLD:
        return HealthStatus.RED
    if warning:
        return HealthStatus.YELLOW
    return HealthStatus.GREEN


def read_health(*, measured_at: datetime | None = None, error: str = "") -> HealthReport:
    """Read the registry without writing. Retain available rows when the current verdict is unknown."""
    issues: tuple[KnownIssue, ...] = ()
    try:
        issues = tuple(KnownIssue.objects.open())
        # Resolved rows still date an otherwise empty registry.
        measured_at = measured_at or KnownIssue.objects.aggregate(latest=Max("last_seen"))["latest"]
    except Exception as exc:
        error = "Health registry could not be read"
        if isinstance(exc, (DatabaseError, OSError)):
            warn_throttled(logger, "health-read", error, exc_info=True)
        else:
            logger.exception(error)
        measured_at = None
    status = HealthStatus.UNKNOWN if error else _status_from_issues(issues)
    return HealthReport(status=status, open_issues=issues, measured_at=measured_at, error=error)


def reconcile_health() -> HealthReport:
    """Collect live signals, upsert a row per signal, auto-resolve cleared ones.

    The writing entry point: called from the loop tick and from ``health show``.
    On a COMPLETE observation every auto-derived row whose signal is no longer live
    auto-resolves; manual rows are untouched. When a source could not be read the
    auto-resolve is suspended for that tick (its fingerprints are unknown, not
    cleared) and each unread source is recorded as its own CRITICAL, so the tick
    reads RED rather than reporting the unreadable factory as healthy. Returns the
    fresh :class:`HealthReport`. A failed observation returns an unknown verdict
    with the last available registry evidence.
    """
    try:
        collection = collect_signals()
        signals = [*collection.signals, *_unread_source_signals(collection.unread)]
        for signal in signals:
            KnownIssue.objects.record_signal(signal)
        KnownIssue.objects.reconcile({s.fingerprint for s in signals}, complete=collection.complete)
    except Exception:
        logger.exception("Health observation failed")
        return read_health(error="Health observation failed")
    return read_health(measured_at=timezone.now())
