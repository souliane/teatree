"""The gates between a factory merge request and its merge, read once at its head."""

from dataclasses import dataclass
from enum import StrEnum

MERGE_TRANSITION = "merge"


class GateState(StrEnum):
    MET = "met"
    MISSING = "missing"
    WAITING = "waiting"
    UNCHECKED = "unchecked"
    NOT_APPLICABLE = "n/a"


class Gate(StrEnum):
    BRANCH = "branch current"
    THREADS = "threads resolved"
    CI = "CI green"
    E2E = "e2e runs"
    REVIEW = "cold review"
    RESURRECTED = "resurrected tests"
    CRITIC = "merge critic"
    APPROVAL = "owner approval"
    CLEAR = "CLEAR"


@dataclass(frozen=True, slots=True)
class GateRow:
    gate: Gate
    state: GateState
    detail: str = ""

    @property
    def is_open(self) -> bool:
        return self.state not in {GateState.MET, GateState.NOT_APPLICABLE}

    def wait_reason(self, head: str) -> str:
        if not self.is_open:
            return ""
        if self.gate is Gate.CI:
            return f"the required checks are not green at {head[:8]}: {self.detail}"
        return f"{self.gate}: {self.detail}"


@dataclass(frozen=True, slots=True)
class MergeGates:
    head: str
    rows: tuple[GateRow, ...]
    items: tuple[str, ...] = ()
    work: tuple[str, ...] = ()
    attribution: tuple[str, ...] = ()

    def row(self, gate: Gate) -> GateRow:
        return next(row for row in self.rows if row.gate is gate)

    def first_open(self, *gates: Gate) -> GateRow | None:
        return next((row for row in self.rows if row.gate in gates and row.is_open), None)
