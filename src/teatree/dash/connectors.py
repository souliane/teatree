"""The connectors each overlay checks before its loops run, their last recorded health, and how forge events arrive."""

from dataclasses import dataclass

from teatree.core.connector_preflight import connector_finding
from teatree.core.factory.report import ReportKind
from teatree.core.intake.forge_transport import EventSource, event_sources
from teatree.core.models import KnownIssue
from teatree.core.overlay_loader import get_all_overlays

_HEALTH_OF_OPEN_FINDING = {
    ReportKind.ACCESS_REFUSED: ("Refused", "danger"),
    ReportKind.CONNECTOR_UNVERIFIED: ("Not checked yet", "warn"),
}
_NO_REFUSAL = ("No problem seen", "ok")


@dataclass(frozen=True, slots=True)
class ConnectorRow:
    overlay: str
    connector: str
    health: str
    health_tone: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ConnectorsView:
    connectors: tuple[ConnectorRow, ...]
    event_sources: tuple[EventSource, ...]
    error: str = ""

    @classmethod
    def degraded(cls, error: str) -> "ConnectorsView":
        return cls((), (), error)


def build_connectors_view() -> ConnectorsView:
    declared = [
        (name, probe.connector, connector_finding(name, probe.connector).fingerprint)
        for name, overlay in sorted(get_all_overlays().items())
        for probe in overlay.connector_preflight()
    ]
    findings = {
        issue.fingerprint: issue
        for issue in KnownIssue.objects.open().filter(fingerprint__in=[fingerprint for *_, fingerprint in declared])
    }
    rows = []
    for overlay, connector, fingerprint in dict.fromkeys(declared):
        issue = findings.get(fingerprint)
        health, health_tone = _HEALTH_OF_OPEN_FINDING.get(issue.kind, _NO_REFUSAL) if issue else _NO_REFUSAL
        rows.append(ConnectorRow(overlay, connector, health, health_tone, issue.summary if issue else ""))
    return ConnectorsView(tuple(rows), event_sources())
