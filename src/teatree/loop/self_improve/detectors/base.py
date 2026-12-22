"""Base ``SelfImproveDetector`` protocol + ``DetectorReport`` value object.

A self-improve detector is a ``Scanner`` (it returns ``ScanSignal`` rows
for the rendering pass) plus a richer ``DetectorReport`` carrying the
dedup contract: ``dedup_key`` / ``state_hash`` / ladder ceiling /
``auto_fix`` flag.  The schedule module reads the reports and decides
whether a firing fires fresh, dedups against an existing row, or
escalates one rung.
"""

from dataclasses import dataclass
from typing import ClassVar, Protocol, runtime_checkable

from teatree.core.models.self_improve_firing import SelfImproveFiring
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.self_improve.detector_report import ActionRung, DetectorReport

__all__ = [
    "ActionRung",
    "ConfidenceAwareDetector",
    "DetectorReport",
    "DetectorScan",
    "SelfImproveDetector",
    "fresh_or_escalated",
]


@dataclass(frozen=True, slots=True)
class DetectorScan:
    reports: list[DetectorReport]
    complete: bool = True
    reason: str | None = None
    protected_keys: frozenset[str] = frozenset()
    protected_prefixes: tuple[str, ...] = ()
    candidate_keys: frozenset[str] | None = None
    reopen_keys: frozenset[str] = frozenset()


@runtime_checkable
class ConfidenceAwareDetector(Protocol):
    def detect_checked(self) -> DetectorScan: ...


@runtime_checkable
class SelfImproveDetector(Protocol):
    """Protocol every Phase 1 detector implements."""

    name: ClassVar[str]
    tier: ClassVar[str]
    severity: ClassVar[str]
    max_rung: ClassVar[str]
    auto_fix: ClassVar[bool]

    def scan(self) -> list[ScanSignal]: ...  # pragma: no branch

    def detect(self) -> list[DetectorReport]: ...  # pragma: no branch


def fresh_or_escalated(report: DetectorReport, firing: SelfImproveFiring | None) -> bool:
    """Return ``True`` iff this report should advance the action ladder.

    ``None`` firing ⇒ first observation, advance.  Same ``state_hash``
    ⇒ within cool-down, hold.  Different ``state_hash`` ⇒ evidence
    changed, advance one rung.
    """
    if firing is None:
        return True
    if firing.resolved_at is not None:
        return True
    return firing.state_hash != report.state_hash
