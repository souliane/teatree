import datetime as dt
from typing import ClassVar

from django.utils import timezone

from teatree.box_probe.forge_reach_record import FailingDestination, RecordState, family_name
from teatree.core.factory.report import Severity
from teatree.incidents.forge_outage import ForgeOutage
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.self_improve.dedup import canonical_key, state_hash
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport, DetectorScan

_OUTAGE_KIND = "forge_unreachable"
_NETWORK_ACTION = (
    "Read `t3 teatree box forge-reach` for the per-address record. When only port 443 of one destination fails "
    "while port 80 and the other destinations answer, the gateway may be out of source ports for it, which the flow "
    "counts at the failing minutes (`at failures`) test: counts that reach the NAT's per-destination limit "
    "confirm it, counts well below it point at the remote side. A confirmed cause belongs to the "
    "network gateway in front of the host."
)
_PROBE_ACTION = (
    "Find why the forge-reach probe stopped writing its record, and confirm `t3 teatree box forge-reach` shows "
    "fresh samples."
)


class FactoryHealthIncidentDetector:
    name: ClassVar[str] = "factory_health"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = Severity.ERROR
    max_rung: ClassVar[str] = ActionRung.TICKET
    auto_fix: ClassVar[bool] = False
    always_on: ClassVar[bool] = True

    def detect(self) -> list[DetectorReport]:
        return self.detect_checked().reports

    def detect_checked(self) -> DetectorScan:
        return DetectorScan(self._network_reports(ForgeOutage.read(timezone.now()), timezone.now()))

    def scan(self) -> list[ScanSignal]:
        return [report.to_signal() for report in self.detect()]

    def _network_reports(self, outage: ForgeOutage, now: dt.datetime) -> list[DetectorReport]:
        reports = [
            self._report(
                f"network:{item.destination}",
                kind=_OUTAGE_KIND,
                summary=self._outage_summary(item),
                evidence=[item.destination, *item.families],
                action=_NETWORK_ACTION,
            )
            for item in outage.failing
        ]
        if outage.record.state is RecordState.STALE:
            directory = str(outage.record.directory)
            reports.append(
                self._report(
                    "network:probe_stale",
                    kind="probe_stale",
                    summary=f"the forge-reach record {directory} is stale: {outage.record.describe_age(now)}",
                    evidence=[directory],
                    action=_PROBE_ACTION,
                )
            )
        return reports

    @staticmethod
    def _outage_summary(item: FailingDestination) -> str:
        families = ", ".join(family_name(family) for family in item.families)
        code = "" if item.latest.errno is None else f", errno {item.latest.errno}"
        return (
            f"{item.destination} is unreachable from the factory box over {families}: "
            f"{item.failed} of {item.total} connects failed in the last 15 minutes, "
            f"the latest a {item.latest.outcome}{code} from {item.latest.vantage}, "
            f"the first at {item.first.at:%H:%M} UTC"
        )

    def _report(self, identity: str, *, kind: str, summary: str, evidence: list[str], action: str) -> DetectorReport:
        return DetectorReport(
            detector=self.name,
            dedup_key=canonical_key(self.name, identity),
            state_hash=state_hash(kind, *sorted(evidence)),
            severity=self.severity,
            max_rung=ActionRung.TICKET,
            requested_rung=ActionRung.SLACK if kind == _OUTAGE_KIND else ActionRung.TICKET,
            summary=summary,
            payload={"kind": kind, "suggested_action": action},
        )
