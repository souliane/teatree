"""The health-view bands, each composed from an existing read-only reader.

Nothing here computes health from scratch — the verdict is ``read_health``, the
loop table is ``loops.live.build_report``, capacity reads the same parked-lane /
token-usage / cost / queue selectors the statusline uses, and the mode band reads
``mode_resolution.resolve_active_mode``. Sharing
the data layer is what keeps this page from drifting from the statusline.
Every band is fail-open on its own so one broken
read degrades that band, never the whole page.
"""

import logging
import os
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import chain

from django.core.cache import cache
from django.db import connection
from django.template.defaultfilters import filesizeformat
from django.utils import timezone

from teatree.config.control_storage import read_control_database_health
from teatree.core.agent_admission import RunPoolOccupancy, read_run_pools
from teatree.core.cost import CostReport, cycle_start, cycle_start_datetime
from teatree.core.factory.operational_health import read_health
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models.anthropic_active_pick import AnthropicActivePick
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.usage_window_state import UsageWindowState
from teatree.credential_inventory import (
    CredentialIdle,
    instance_metered_readings,
    instance_subscription_readings,
    published_instance_credentials,
)
from teatree.dash.templatetags.dash_format import ago
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.loops.live import LoopStatusReport, build_report

logger = logging.getLogger(__name__)

_CHECK_STORAGE = "Check PostgreSQL storage and cleanup statistics."
_RUN_BACKUP = "Check the db_backup loop for errors and run a backup."


@dataclass(frozen=True, slots=True)
class VerdictBand:
    status: str
    open_issues: tuple[KnownIssue, ...]
    error: str | None = None

    @classmethod
    def degraded(cls, message: str) -> "VerdictBand":
        return cls(status="error", open_issues=(), error=message)


@dataclass(frozen=True, slots=True)
class LoopsBand:
    report: LoopStatusReport | None
    worker_dead: bool
    error: str | None = None

    @classmethod
    def degraded(cls, message: str) -> "LoopsBand":
        return cls(report=None, worker_dead=False, error=message)


@dataclass(frozen=True, slots=True)
class ParkedLane:
    lane: str
    cause: str
    resets_at: datetime | None
    detected_at: datetime


@dataclass(frozen=True, slots=True)
class AccountUtilization:
    pass_path: str
    #: ``None`` is a window the router never measured — the page renders it as unknown
    #: rather than as the full headroom a 0.0 would claim.
    utilization_5h: float | None
    utilization_7d: float | None
    is_exhausted: bool
    earliest_reset: datetime | None
    #: The routing scopes currently PINNED to this account ("global" for the unnamed one).
    #: Without it the page shows what every account has left but not which one work is
    #: actually being routed to, so a pin stranded on a spent account is invisible here.
    pinned_scopes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SpendSummary:
    chip: str
    cycle_to_date_usd: float
    projected_month_end_usd: float

    @property
    def so_far(self) -> str:
        return f"${self.cycle_to_date_usd:,.2f}"

    @property
    def at_month_end(self) -> str:
        return f"${self.projected_month_end_usd:,.2f}"


@dataclass(frozen=True, slots=True)
class CapacityBand:
    parked_lanes: tuple[ParkedLane, ...] = ()
    accounts: tuple[AccountUtilization, ...] = ()
    spend: SpendSummary | None = None
    error: str | None = None
    idle: CredentialIdle | None = None
    pools: RunPoolOccupancy | None = None

    @classmethod
    def degraded(cls, message: str) -> "CapacityBand":
        return cls(error=message)


@dataclass(frozen=True, slots=True)
class ModeBand:
    mode: str
    source: str
    error: str | None = None

    @classmethod
    def degraded(cls, message: str) -> "ModeBand":
        return cls(mode="error", source="error", error=message)


@dataclass(frozen=True, slots=True)
class DatabaseBand:
    backup_at: datetime | None = None
    backup_bytes: int = 0
    size_bytes: int | None = None
    volume_free_bytes: int | None = None
    last_vacuum: datetime | None = None
    size_read_failed: bool = False
    volume_read_failed: bool = False
    vacuum_read_failed: bool = False
    backup_read_failure: str = ""
    backup_action: str = ""
    maintenance_action: str = ""
    error: str | None = None

    @property
    def backup_sentence(self) -> str:
        if self.error:
            return "TeaTree cannot read the state of the database."
        if self.backup_read_failure:
            return f"TeaTree cannot read the backups ({self.backup_read_failure})."
        if self.backup_at is None:
            return "No good backup was found."
        made = f"The last good backup was made {ago(self.backup_at)} and takes up {filesizeformat(self.backup_bytes)}."
        return f"{made} That is too old." if self.backup_action else made

    @property
    def maintenance_sentence(self) -> str:
        if self.error:
            return "TeaTree cannot read the database's storage figures."
        sentences = []
        if self.size_bytes is not None:
            sentences.append(f"The database takes {filesizeformat(self.size_bytes)}.")
        elif self.size_read_failed:
            sentences.append("TeaTree cannot read how much space the database takes.")
        if self.volume_free_bytes is not None:
            sentences.append(f"Its disk has {filesizeformat(self.volume_free_bytes)} free.")
        elif self.volume_read_failed:
            sentences.append("TeaTree cannot read how much disk is free.")
        if self.last_vacuum is not None:
            sentences.append(f"PostgreSQL last cleaned up its tables {ago(self.last_vacuum)}.")
        elif self.vacuum_read_failed:
            sentences.append("TeaTree cannot read when PostgreSQL last cleaned up its tables.")
        return " ".join(sentences)

    @classmethod
    def degraded(cls, message: str) -> "DatabaseBand":
        return cls(backup_action=_RUN_BACKUP, maintenance_action=_CHECK_STORAGE, error=message)


@dataclass(frozen=True, slots=True)
class HealthView:
    verdict: VerdictBand
    loops: LoopsBand
    capacity: CapacityBand
    mode: ModeBand
    database: DatabaseBand

    def headline(self, incidents: int) -> str:
        """The page's finding: whether everything is fine, else how many things ask for a look."""
        issues = sum(issue.severity != KnownIssue.Severity.INFO for issue in self.verdict.open_issues)
        broken = [self.verdict.error, self.loops.error, self.capacity.error, self.mode.error]
        found = issues + incidents + bool(self.loops.worker_dead) + sum(bool(error) for error in broken)
        if not found:
            return "Everything is fine"
        return "1 thing needs attention" if found == 1 else f"{found} things need attention"


def fail_open[Band](build: Callable[[], Band], degrade: Callable[[str], Band], label: str) -> Band:
    """Run one band's reader; degrade THAT band to a visible error on any exception.

    The observability page must never 500 because a single reader raised — one broken
    band shows its error, the other bands still render (the docstring claim at module top).
    """
    try:
        return build()
    except Exception:
        logger.warning("dash health band %r read failed — degrading to an error band", label, exc_info=True)
        return degrade(f"{label} band unavailable — read failed")


def build_health_view() -> HealthView:
    """Compose the health bands. Each band fails open independently."""
    verdict = fail_open(_verdict_band, VerdictBand.degraded, "verdict")
    loops = fail_open(_loops_band, LoopsBand.degraded, "loops")
    return HealthView(
        verdict=verdict,
        loops=loops,
        capacity=fail_open(lambda: _capacity_band(loops.report), CapacityBand.degraded, "capacity"),
        mode=fail_open(_mode_band, ModeBand.degraded, "mode"),
        database=fail_open(_database_band, DatabaseBand.degraded, "control database"),
    )


def _database_band() -> DatabaseBand:
    health = read_control_database_health(connection)
    return DatabaseBand(
        backup_at=health.backup.at if health.backup is not None else None,
        backup_bytes=health.backup.size if health.backup is not None else 0,
        size_bytes=health.server.size_bytes if health.server is not None else None,
        volume_free_bytes=health.maintenance.volume_free_bytes,
        last_vacuum=health.maintenance.last_vacuum,
        size_read_failed=health.server is None,
        volume_read_failed=not health.maintenance.volume_readable,
        vacuum_read_failed=not health.maintenance.vacuum_readable,
        backup_read_failure=health.backup_read_failure,
        backup_action=_RUN_BACKUP if health.backup_needs_attention else "",
        maintenance_action=_CHECK_STORAGE if health.maintenance.read_failed else "",
    )


_SEVERITY_RANK = {severity: rank for rank, severity in enumerate(KnownIssue.Severity)}


def _attention_first(issues: tuple[KnownIssue, ...]) -> tuple[KnownIssue, ...]:
    return tuple(
        sorted(
            issues,
            key=lambda issue: (_SEVERITY_RANK.get(issue.severity, len(_SEVERITY_RANK)), -issue.last_seen.timestamp()),
        )
    )


def _verdict_band() -> VerdictBand:
    report = read_health()
    return VerdictBand(
        status=str(report.status), open_issues=_attention_first(report.open_issues), error=report.error or None
    )


def _loops_band() -> LoopsBand:
    report = build_report()
    worker_dead = not report.owner.is_live and not any(slot.held for slot in report.infra_slots)
    return LoopsBand(report=report, worker_dead=worker_dead)


def _capacity_band(report: LoopStatusReport | None) -> CapacityBand:
    windows = tuple(UsageWindowState.objects.active().order_by("detected_at"))
    credentials = published_instance_credentials() if os.environ.get(ROLE_SETTING) == Role.ADMIN else None
    readings = tuple(instance_subscription_readings(credentials=credentials))
    keys = instance_metered_readings(credentials=credentials)
    return CapacityBand(
        parked_lanes=_parked_lanes(windows),
        accounts=_account_utilizations(readings),
        spend=_spend_summary(),
        idle=CredentialIdle.read(
            timezone.now(), credentials=credentials, readings=chain(readings, keys), windows=windows
        ),
        pools=read_run_pools(
            report.generated_at if report else timezone.now(),
            active_leases=report.active_run_leases if report else None,
        ),
    )


def _parked_lanes(rows: tuple[UsageWindowState, ...]) -> tuple[ParkedLane, ...]:
    return tuple(
        ParkedLane(lane=row.lane, cause=row.cause, resets_at=row.resets_at, detected_at=row.detected_at) for row in rows
    )


def _account_utilizations(readings: tuple[AnthropicTokenUsage, ...]) -> tuple[AccountUtilization, ...]:
    pinned: dict[str, list[str]] = defaultdict(list)
    for pick in AnthropicActivePick.objects.all():
        pinned[pick.pass_path].append(f"{pick.kind}:{pick.scope or 'global'}")
    return tuple(
        AccountUtilization(
            pass_path=row.pass_path,
            utilization_5h=row.utilization_5h,
            utilization_7d=row.utilization_7d,
            is_exhausted=row.is_exhausted,
            earliest_reset=row.earliest_reset,
            pinned_scopes=tuple(pinned.get(row.pass_path, ())),
        )
        for row in readings
    )


#: Cache key + TTL for the cycle-to-date spend aggregate. The health page polls
#: every ~5s; the aggregate is a full cycle-to-date ``TaskAttempt`` scan, so it is
#: recomputed at most once per TTL instead of once per poll. A short
#: TTL keeps the chip fresh while collapsing the poll storm to one scan.
_SPEND_CACHE_KEY = "dash:health:spend_summary"
_SPEND_CACHE_TTL = 30
_SPEND_MISS = object()


def _spend_summary() -> SpendSummary | None:
    """Cached cycle-to-date spend chip — recomputed at most once per TTL, not per poll.

    Wraps :func:`_compute_spend_summary` in a short-TTL cache so the health page's
    ~5s htmx poll no longer triggers a full-table cost aggregate on every request.
    A ``None`` (fail-open) result is cached too, so a broken cost read is not
    re-hammered every poll.
    """
    cached = cache.get(_SPEND_CACHE_KEY, _SPEND_MISS)
    if cached is not _SPEND_MISS:
        return cached
    result = _compute_spend_summary()
    cache.set(_SPEND_CACHE_KEY, result, _SPEND_CACHE_TTL)
    return result


def _compute_spend_summary() -> SpendSummary | None:
    """Cycle-to-date SDK-equivalent spend (the ``t3 cost`` read).

    Composes the same ``CostReport`` the ``cost`` command builds, directly rather
    than shelling out. Fail-open to ``None`` so a broken cost read leaves the band
    without a spend chip instead of blanking the page.
    """
    try:
        today = timezone.localdate()
        start_dt = cycle_start_datetime(today)
        breakdown = TaskAttempt.objects.filter(started_at__gte=start_dt).cost_breakdown()
        report = CostReport.build(breakdown, cycle_start_date=cycle_start(today), today=today)
    except Exception:
        logger.warning("dash spend summary read failed — omitting spend chip", exc_info=True)
        return None
    return SpendSummary(
        chip=report.chip(),
        cycle_to_date_usd=round(breakdown.total_usd, 4),
        projected_month_end_usd=round(report.projected_month_end_usd, 4),
    )


def _mode_band() -> ModeBand:
    resolved = resolve_active_mode()
    return ModeBand(mode=resolved.name, source=resolved.source)
