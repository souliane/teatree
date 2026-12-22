"""The row a box-probe check returns, the names of the checks other code reads, and the health dir setting."""

from dataclasses import dataclass
from enum import StrEnum

STARTED_TICKETS_CHECK = "started-tickets"
OWNER_ASK_STALLED_CHECK = "owner-ask-stalled"
RED_OWN_MR_CHECK = "red-own-mr"
COORDINATOR_CHECK = "coordinator"
AI_CREDENTIAL_CHECK = "ai-credential"
HEALTH_DIR_SETTING = "T3_WORKER_HEALTH_DIR"
PROGRESS_FINDINGS = frozenset({OWNER_ASK_STALLED_CHECK})


class State(StrEnum):
    OK = "ok"
    WARN = "warn"
    RED = "red"


@dataclass(frozen=True, slots=True)
class Row:
    check: str
    state: State
    detail: str

    def render(self) -> str:
        return f"{self.check}\t{self.state}\t{' '.join(self.detail.split())}"


def failing(rows: list[Row]) -> list[Row]:
    """The red rows that fail a deploy: a progress finding is reported red and never held against it."""
    return [row for row in rows if row.state is State.RED and row.check not in PROGRESS_FINDINGS]
