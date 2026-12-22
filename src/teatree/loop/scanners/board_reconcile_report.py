"""The board reconcile's report vocabulary — one ticket's outcome and a run's record.

Its own module so ``board_reconcile`` stays the rules and their forge reads, and so the
CLI sweep can render a report without importing the janitor's internals.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from teatree.core.models import MergeAudit
from teatree.loop.scanners.base import ScanSignal


class BoardAction(StrEnum):
    """What the reconcile did to one ticket.

    ``REFUSED`` is the walk an FSM gate stopped short — reported, never swallowed,
    with whatever partial progress persisted before the refusal.
    """

    ADVANCED_MERGED = "advanced_merged"
    ADVANCED_DELIVERED = "advanced_delivered"
    IGNORED_CLOSED = "ignored_closed"
    IGNORED_ISSUE_CLOSED = "ignored_issue_closed"
    REVIEW_CLOSED = "review_closed"
    REVIVED_REOPENED = "revived_reopened"
    REOPENED_UNMERGED = "reopened_unmerged"
    HELD_FOR_REMAINDER = "held_for_remainder"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class BoardTransition:
    """One ticket's reconciliation outcome — what changed, and on what evidence."""

    ticket_id: int
    issue_url: str
    from_state: str
    to_state: str
    action: BoardAction
    reason: str
    applied: bool
    error: str = ""

    def unaudited_flag(self) -> str:
        unaudited = (
            self.action is BoardAction.ADVANCED_MERGED
            and not MergeAudit.objects.filter(clear__ticket_id=self.ticket_id).exists()
        )
        return " (no merge audit)" if unaudited else ""

    def signal(self) -> ScanSignal:
        moved = f"Ticket #{self.ticket_id} {self.from_state} → {self.to_state} ({self.reason})"
        return ScanSignal(
            kind="board.reconciled",
            summary=f"{moved}{self.unaudited_flag()}",
            payload={
                "ticket_id": self.ticket_id,
                "issue_url": self.issue_url,
                "from_state": self.from_state,
                "to_state": self.to_state,
                "action": str(self.action),
                "reason": self.reason,
            },
        )

    def line(self) -> str:
        if self.action is BoardAction.REFUSED:
            landing = f"{self.to_state} " if self.to_state != self.from_state else ""
            return f"  #{self.ticket_id} {self.from_state} → {landing}refused: {self.error}"
        prefix = "  " if self.applied else "  [dry-run] "
        return f"{prefix}#{self.ticket_id} {self.from_state} → {self.to_state} ({self.reason})"


@dataclass(frozen=True, slots=True)
class BoardReconcileReport:
    """What one reconcile run changed, why, and how much forge work it spent."""

    transitions: tuple[BoardTransition, ...]
    probes: int
    dry_run: bool
    facts: dict[str, int] = field(default_factory=dict)

    @property
    def applied(self) -> tuple[BoardTransition, ...]:
        return tuple(t for t in self.transitions if t.applied)

    @property
    def refused(self) -> tuple[BoardTransition, ...]:
        return tuple(t for t in self.transitions if t.action is BoardAction.REFUSED)

    def lines(self) -> list[str]:
        """The human-readable record — the janitor's own evidence, not the tick's."""
        attempted = self.facts.get("attempted", 0)
        settled = self.facts.get("settled", 0)
        unknown = self.facts.get("unknown", 0)
        facts = [f"PR facts: {attempted} attempted, {settled} settled, {unknown} unknown."] if attempted else []
        if not self.transitions:
            return facts or ["Board already reconciled — nothing to advance."]
        moved = [t for t in self.transitions if t.action is not BoardAction.REFUSED]
        verb = "would be reconciled" if self.dry_run else "reconciled"
        lines = [*facts, *(t.line() for t in self.transitions)]
        if moved:
            lines.append(f"{len(moved)} ticket(s) {verb}.")
        if self.refused:
            lines.append(f"{len(self.refused)} ticket(s) skipped (gate-refused).")
        return lines
