"""What the cards read from the control database: tasks, parks, questions and the chain artifacts."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import Q, Sum

from teatree.core.cycle_time.timeline import engagements_for_tickets, last_real_attempt_ends, ticket_attempts
from teatree.core.cycle_time.work_intervals import Engagement, merged_intervals
from teatree.core.modelkit.owner_action import MARKER_PREFIX
from teatree.core.modelkit.phases import PUSHING_PHASES
from teatree.core.models import DeferredQuestion, Task, TaskAttempt, Ticket
from teatree.scorecard.attribution import park_class
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.constants import WAITS_KEY
from teatree.scorecard.fold import Tag

#: A finished round that is on the forge within this time of finishing is not stranded.
STRANDED_GRACE = timedelta(minutes=30)
_SECONDS_PER_HOUR = 3600.0
_TOKEN_COLUMNS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


@dataclass(frozen=True, slots=True)
class TaskFact:
    id: int
    phase: str
    status: str
    failure_kind: str
    created_at: datetime | None
    admitted_at: datetime | None
    not_before: datetime | None
    ended_at: datetime | None
    by_hand: bool


@dataclass(frozen=True, slots=True)
class Stranded:
    task_id: int
    start: datetime
    end: datetime

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / _SECONDS_PER_HOUR


def task_facts(ticket_id: int) -> list[TaskFact]:
    tasks = list(Task.objects.filter(ticket_id=ticket_id).order_by("pk"))
    ends = last_real_attempt_ends([task.pk for task in tasks])
    return [
        TaskFact(
            id=task.pk,
            phase=task.phase,
            status=task.status,
            failure_kind=task.failure_kind,
            created_at=task.created_at,
            admitted_at=task.admitted_at,
            not_before=task.not_before,
            ended_at=ends.get(task.pk),
            by_hand=task.recorded_by_hand(),
        )
        for task in tasks
    ]


def park_tags(ticket_id: int, tasks: Sequence[TaskFact], window_end: datetime) -> list[Tag]:
    parks: dict[int, list[tuple[datetime, str]]] = defaultdict(list)
    for task_id, started_at, error in (
        ticket_attempts([ticket_id]).filter(parked=True).values_list("task_id", "started_at", "error")
    ):
        parks[task_id].append((started_at, error))
    by_id = {task.id: task for task in tasks}
    terminal = Task.Status.terminal()
    tags: list[Tag] = []
    for task_id, rows in parks.items():
        task = by_id.get(task_id)
        if task is None:
            continue
        rows.sort()
        finished_at = task.ended_at if task.status in terminal else None
        for index, (started_at, error) in enumerate(rows):
            next_park = rows[index + 1][0] if index + 1 < len(rows) else window_end
            readmitted = task.admitted_at if task.admitted_at and task.admitted_at > started_at else window_end
            end = min(next_park, readmitted, finished_at or window_end, window_end)
            if end > started_at:
                tags.append(Tag(started_at, end, park_class(error), "park"))
    return tags


def admission_tags(tasks: Sequence[TaskFact], window_end: datetime) -> list[Tag]:
    """A wait between creating a task and admitting it.

    A scheduled start is the factory's. The rest has no recorded cause and stays UNCLASSIFIED: a free seat is
    OWN_INFRA only when the admission records it, which it does not yet.
    """
    tags: list[Tag] = []
    for task in tasks:
        if task.created_at is None:
            continue
        admitted = task.admitted_at or (window_end if task.status == Task.Status.PENDING else None)
        if admitted is None or admitted <= task.created_at:
            continue
        waits_from = task.created_at
        if task.not_before is not None and task.not_before > task.created_at:
            scheduled_until = min(task.not_before, admitted)
            tags.append(Tag(task.created_at, scheduled_until, CauseClass.FACTORY, "scheduled start"))
            waits_from = scheduled_until
        if admitted > waits_from:
            tags.append(Tag(waits_from, admitted, CauseClass.UNCLASSIFIED, "admission wait, cause not recorded"))
    return tags


def question_tags(ticket_id: int, window_end: datetime) -> list[Tag]:
    rows = DeferredQuestion.objects.filter(
        Q(parked_task__ticket_id=ticket_id) | Q(task_session__ticket_id=ticket_id)
    ).values_list("created_at", "answered_at", "dismissed_at", "dedupe_marker", "parked_task_id")
    tags: list[Tag] = []
    for created, answered, dismissed, marker, parked_task_id in rows:
        fence = marker.startswith(f"{MARKER_PREFIX}attest:") and parked_task_id
        cause = CauseClass.FACTORY if fence else CauseClass.EXTERNAL_OWNER
        tags.append(Tag(created, answered or dismissed or window_end, cause, "attestation fence" if fence else "owner"))
    return tags


def stranded_rounds(tasks: Sequence[TaskFact], versions: Sequence[datetime], window_end: datetime) -> list[Stranded]:
    """Finished pushing rounds the forge did not see within the grace period: after the first version, or shipping."""
    first = min(versions, default=None)
    found: list[Stranded] = []
    for task in tasks:
        if task.status != Task.Status.COMPLETED or task.ended_at is None or task.phase not in PUSHING_PHASES:
            continue
        if not (task.phase == "shipping" or (first is not None and task.ended_at >= first)):
            continue
        stop = min((version for version in versions if version > task.ended_at), default=window_end)
        if stop - task.ended_at > STRANDED_GRACE:
            found.append(Stranded(task.id, task.ended_at, stop))
    return found


def working_hours(ticket_id: int, start: datetime, end: datetime) -> float:
    engagements = [
        engagement
        for (each_id, _phase), rows in engagements_for_tickets([ticket_id]).items()
        if each_id == ticket_id
        for engagement in rows
    ]
    clipped = merged_intervals(
        (Engagement(e.start, e.end or end, e.task_id) for e in engagements), start=start, end=end
    )
    return sum((upper - lower).total_seconds() for lower, upper in clipped) / _SECONDS_PER_HOUR


@dataclass(frozen=True, slots=True)
class Spend:
    cost_usd: float
    estimated_usd: float
    tokens: int

    @property
    def estimated_share(self) -> float:
        return self.estimated_usd / self.cost_usd if self.cost_usd else 0.0


def spend(ticket_id: int) -> Spend:
    """What the ticket's attempts cost, how much of it is a price-table estimate, and every token they used."""
    totals = TaskAttempt.objects.filter(task__ticket_id=ticket_id).aggregate(
        cost=Sum("cost_usd"),
        estimated=Sum("cost_usd", filter=Q(cost_is_estimated=True)),
        **{column: Sum(column) for column in _TOKEN_COLUMNS},
    )
    tokens = sum(int(totals[column] or 0) for column in _TOKEN_COLUMNS)
    return Spend(float(totals["cost"] or 0.0), float(totals["estimated"] or 0.0), tokens)


def owner_answers(ticket_id: int) -> list[int]:
    return list(
        DeferredQuestion.objects.filter(
            Q(parked_task__ticket_id=ticket_id) | Q(task_session__ticket_id=ticket_id), answered_at__isnull=False
        ).values_list("pk", flat=True)
    )


def annotated_tags(ticket: Ticket) -> list[Tag]:
    """The waits a person recorded on the ticket (``scorecard annotate``): dated, outside the factory, with a reason."""
    tags: list[Tag] = []
    for entry in (ticket.extra or {}).get(WAITS_KEY) or []:
        if not isinstance(entry, dict):
            continue
        tags.append(
            Tag(
                datetime.fromisoformat(str(entry["start"])),
                datetime.fromisoformat(str(entry["end"])),
                CauseClass.EXTERNAL_OWNER,
                str(entry.get("reason", "")),
            )
        )
    return tags
