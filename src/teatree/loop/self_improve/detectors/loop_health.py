"""Loop fleet and scanner failure incidents for the cheap monitor tier."""

import datetime as dt
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import ClassVar, Protocol

from django.utils import timezone

from teatree.core.factory.report import Severity
from teatree.core.models.scanner_fault import ScannerFault
from teatree.core.models.self_improve_firing import SelfImproveFiring
from teatree.core.repair_loop import terminal_reason_fingerprint
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.self_improve.dedup import canonical_key, state_hash
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport, DetectorScan

logger = logging.getLogger(__name__)

_CAUSE_DIGITS = 16


class StaleReading(Protocol):
    @property
    def name(self) -> str: ...


class DeadlinedReading(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def kills(self) -> int: ...


class HealthReading(Protocol):
    @property
    def unexplained(self) -> tuple[StaleReading, ...]: ...

    @property
    def deadlined(self) -> tuple[DeadlinedReading, ...]: ...

    @property
    def driverless(self) -> tuple[str, ...]: ...

    @property
    def frozen_fleet(self) -> bool: ...

    @property
    def fleet_admits(self) -> bool: ...


@dataclass(slots=True)
class LoopHealthDetector:
    name: ClassVar[str] = "loop_health"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = Severity.ERROR
    max_rung: ClassVar[str] = ActionRung.TICKET
    auto_fix: ClassVar[bool] = False
    always_on: ClassVar[bool] = True

    read_health: Callable[[dt.datetime], HealthReading] | None = None

    def detect(self) -> list[DetectorReport]:
        return self.detect_checked().reports

    def scan(self) -> list[ScanSignal]:
        return [report.to_signal() for report in self.detect()]

    def _loop_report(self, category: str, names: tuple[str, ...]) -> DetectorReport:
        return DetectorReport(
            detector=self.name,
            dedup_key=canonical_key(self.name, f"loop::{category}"),
            state_hash=state_hash(*names),
            severity=self.severity,
            max_rung=self.max_rung,
            summary=f"Loop {category}: {', '.join(names)}",
            payload={"kind": f"loop_{category}", "loops": names},
            requested_rung=ActionRung.TICKET,
        )

    def cause_key(self, fault: ScannerFault) -> str:
        """The dedup key of *fault*'s cause: scanners failing the same way share one incident."""
        cause = terminal_reason_fingerprint(f"{fault.error_class}: {fault.detail}")[:_CAUSE_DIGITS]
        return canonical_key(self.name, f"cause::{cause}")

    def _cause_reports(self, faults: "Iterable[ScannerFault]", unresolved_keys: set[str]) -> list[DetectorReport]:
        by_cause: dict[str, list[ScannerFault]] = {}
        for fault in faults:
            by_cause.setdefault(self.cause_key(fault), []).append(fault)
        return [self._cause_report(key, group, unresolved_keys) for key, group in by_cause.items()]

    def _cause_report(self, cause_key: str, faults: list[ScannerFault], unresolved_keys: set[str]) -> DetectorReport:
        """One report per cause; a group keeps the per-scanner key a still-open firing was filed under."""
        scanners = sorted(fault.scanner for fault in faults)
        legacy = (canonical_key(self.name, f"scanner::{scanner}") for scanner in scanners)
        dedup_key = next((key for key in legacy if key in unresolved_keys), cause_key)
        persisted = dedup_key in unresolved_keys
        error_class, detail = faults[0].error_class, faults[0].detail
        return DetectorReport(
            detector=self.name,
            dedup_key=dedup_key,
            state_hash=state_hash(error_class, "persisted") if persisted else state_hash(error_class),
            severity=self.severity,
            max_rung=self.max_rung,
            summary=f"Scanners {', '.join(scanners)} failing: {error_class}: {detail}",
            payload={"kind": "scanner_fault", "scanners": scanners, "error_class": error_class},
            requested_rung=ActionRung.TICKET if persisted else ActionRung.STATUSLINE,
        )

    def detect_checked(self) -> DetectorScan:
        from teatree.core.overlay_loader import get_all_overlays

        now = timezone.now()
        incident_hooks = [overlay.incidents for overlay in get_all_overlays().values()]
        incidents = next((hook for hook in incident_hooks if hook is not None), None)
        cutoff = now - dt.timedelta(days=1)
        faults = (
            incidents.unexplained_scanner_faults(cutoff)
            if incidents is not None
            else ScannerFault.objects.recent_open(cutoff)
        )
        unresolved_keys = set(
            SelfImproveFiring.objects.filter(detector=self.name, resolved_at__isnull=True).values_list(
                "dedup_key", flat=True
            )
        )
        reports = self._cause_reports(faults, unresolved_keys)
        loop_prefix = canonical_key(self.name, "loop::")
        if self.read_health is None:
            return DetectorScan(
                reports,
                complete=False,
                reason="loop_health_unavailable",
                protected_prefixes=(loop_prefix,),
            )
        try:
            health = self.read_health(now)
        except Exception:
            logger.exception("Loop health reading failed")
            return DetectorScan(
                reports,
                complete=False,
                reason="loop_health_unreadable",
                protected_prefixes=(loop_prefix,),
            )
        deadlined = {row.name for row in health.deadlined}
        unexplained = tuple(row.name for row in health.unexplained if row.name not in deadlined)
        if unexplained:
            reports.append(self._loop_report("unexplained_stale", unexplained))
        if health.deadlined:
            reports.append(self._loop_report("deadlined", tuple(row.name for row in health.deadlined)))
        if health.driverless:
            reports.append(self._loop_report("driverless", health.driverless))
        if health.frozen_fleet and health.fleet_admits:
            reports.append(self._loop_report("frozen_fleet", ("all measured loops",)))
        return DetectorScan(reports)
