"""Health rows for the task relevance rule: each must read 0; above 0 is a bug to fix, never a state to clean."""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Exists, OuterRef
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.factory.task_relevance import irrelevant_open_tasks, stored_phase_key
from teatree.core.factory.task_retirement import Outcome, kept_for_push_outcome
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.known_issue import KnownIssue

SUPERSEDED_COUNT_WINDOW = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class SupersededCounts:
    before_a_run: int
    after_a_run_started: int

    @property
    def line(self) -> str:
        days = SUPERSEDED_COUNT_WINDOW.days
        return (
            f"superseded in the last {days} days: {self.before_a_run} stopped before a run, "
            f"{self.after_a_run_started} after a run started"
        )


def superseded_counts() -> SupersededCounts:
    """Tasks retired as superseded within the window, split by whether a run had already been spent on them."""
    retired = Task.objects.filter(
        failure_kind=FailureKind.SUPERSEDED, created_at__gte=timezone.now() - SUPERSEDED_COUNT_WINDOW
    )
    ran = retired.filter(Exists(TaskAttempt.objects.excluding_parks().filter(task_id=OuterRef("pk")))).count()
    return SupersededCounts(before_a_run=retired.count() - ran, after_a_run_started=ran)


def duplicate_phase_ticket_count() -> int:
    """How many tickets hold more than one open task in the same phase, aliases folded together."""
    open_rows = Task.objects.filter(status__in=Task.Status.active()).values_list("ticket_id", "phase")
    per_phase = Counter((ticket_id, stored_phase_key(phase)) for ticket_id, phase in open_rows)
    return len({ticket_id for (ticket_id, _phase), count in per_phase.items() if count > 1})


def _breaches_and_kept_for_push() -> tuple[int, Counter[Outcome]]:
    """Irrelevant open rows, split into breaches and the never-run rows kept, counted per reason they are kept."""
    rows = list(irrelevant_open_tasks().select_related("ticket"))
    kept = Counter(
        outcome
        for task in rows
        if task.status == Task.Status.PENDING and (outcome := kept_for_push_outcome(task)) is not None
    )
    return len(rows) - kept.total(), kept


def task_relevance_signals() -> SignalCollection:
    breaches, kept = _breaches_and_kept_for_push()
    counts = (
        ("task-relevance:irrelevant-open-tasks", "open tasks failing the relevance rule", breaches),
        (
            "task-relevance:kept-for-unpushed-commits",
            "irrelevant open tasks kept for unpushed checkout commits",
            kept[Outcome.KEPT_UNPUSHED],
        ),
        (
            "task-relevance:kept-for-unreadable-checkout",
            "irrelevant open tasks kept because their checkout could not be read",
            kept[Outcome.KEPT_UNREADABLE],
        ),
        (
            "task-relevance:duplicate-open-phase",
            "tickets with more than one open task in a phase",
            duplicate_phase_ticket_count(),
        ),
        (
            "task-relevance:superseded-after-a-run-started",
            "tasks retired as superseded after a run started",
            superseded_counts().after_a_run_started,
        ),
    )
    return SignalCollection(
        tuple(
            HealthSignal(
                fingerprint=fingerprint,
                severity=KnownIssue.Severity.WARNING,
                kind="task_relevance",
                summary=f"{label}: {count}",
            )
            for fingerprint, label, count in counts
            if count > 0
        )
    )
