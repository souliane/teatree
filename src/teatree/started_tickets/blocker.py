"""A venue limit that repeated: recorded on the ticket and named in the health view, never put to the owner."""

from dataclasses import asdict, dataclass

from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.started_tickets import venue_limits

BLOCKER_KEY = "factory_started_ticket_blocker"


@dataclass(frozen=True, slots=True)
class Blocker:
    phase: str
    attempt: int
    fingerprint: str
    reasons: list[str]
    kind: str = "venue_limit"

    @classmethod
    def read(cls, ticket: Ticket) -> "Blocker | None":
        raw = (ticket.extra or {}).get(BLOCKER_KEY)
        return cls(**raw) if raw else None

    @classmethod
    def write(cls, ticket: Ticket, *, phase: str, attempt: TaskAttempt) -> None:
        blocker = cls(
            phase=phase,
            attempt=attempt.pk,
            fingerprint=attempt.error_fingerprint,
            reasons=venue_limits.reasons(attempt),
        )
        ticket.merge_extra(set_keys={BLOCKER_KEY: asdict(blocker)})

    def stands(self, ticket: Ticket) -> bool:
        """No attempt has run since, and no task is queued to run one."""
        newest = (
            TaskAttempt.objects.effective()
            .filter(task__ticket_id=ticket.pk)
            .order_by("-pk")
            .values_list("pk", flat=True)
            .first()
        )
        return newest == self.attempt and not ticket.tasks.filter(status__in=Task.Status.active()).exists()
