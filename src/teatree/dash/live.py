"""The live-work read model: what the factory is executing right now.

The board renders ticket FSM state, which is a LAGGING view — it answers "where did
work get to", never "is anything running at this moment". That left the single question
an operator asks most often about an autonomous system with no surface at all: the only
way to learn what was in flight was to read the database by hand.

Three panels, each a rendering of state that is ALREADY recorded — nothing here is
derived at render time, because a derivation reports today's answer about yesterday's
dispatch:

* **Running** — tasks whose run holds a live claim (``Task.objects.active_claims()``, the
    one answer to "what is running"). Session details come from attempts recorded
    during the current claim, including a finished turn while its session stays open.
* **Waiting** — ``Task.status``: the PENDING tasks and the CLAIMED ones whose worker is gone; work that
    runs is above and not repeated. A queue that is not draining is visible here before it is anywhere else.
* **Outcomes** — a short tail of attempts that have ENDED, with parks marked, so a
    park storm is visible while it happens rather than by counting rows days later.

**No free text an agent produced reaches this page.** A row carries dispatch facts
only — never an attempt's ``error`` body — which is the same rule the session index
follows and the reason a configured secret cannot appear in the response bytes. The
transcript click-through remains the one surface that shows agent output, and it
routes every line through the shared leak-gate redactor first.
"""

import datetime as dt
from dataclasses import dataclass

from django.db.models import OuterRef, Subquery
from django.utils import timezone

from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt, work_started_at
from teatree.core.models.usage_window_state import PARK_ERROR_PREFIXES
from teatree.dash.sessions import read_session_rows
from teatree.dash.skills import skill_bundle
from teatree.utils.humanize import humanize_duration

#: Running tasks listed. A healthy box runs a handful; a cap keeps a runaway
#: fan-out from rendering a page instead of reporting one.
RUNNING_ROWS = 40

#: Queued tasks previewed under the counts — "what is next", not the whole backlog.
QUEUE_PREVIEW_ROWS = 15

#: Terminal outcomes in the tail. Short on purpose: this panel exists to make a park
#: storm or a refusal run visible AS IT HAPPENS, which a long history obscures.
LIVE_OUTCOME_ROWS = 15


@dataclass(frozen=True, slots=True)
class RunningRow:
    """One live claim and the dispatch facts recorded during it."""

    task_id: int
    ticket_id: int | None
    ticket_number: str
    short_description: str
    phase: str
    lane: str
    model: str
    agent_session_id: str
    started_at: dt.datetime | None
    elapsed: str
    skills: tuple[str, ...]
    skills_fault: bool


@dataclass(frozen=True, slots=True)
class QueuedRow:
    """One task that waits: nobody took it yet, or the worker that took it is gone and another one will."""

    task_id: int
    ticket_id: int | None
    ticket_number: str
    short_description: str
    phase: str
    status: str
    claimed_by: str


@dataclass(frozen=True, slots=True)
class OutcomeRow:
    """One attempt that has ENDED — a completion, a refusal, a crash or a park."""

    attempt_id: int
    ticket_id: int | None
    ticket_number: str
    short_description: str
    phase: str
    outcome: str
    exit_code: int | None
    ended_at: dt.datetime | None
    duration: str
    parked: bool
    park_repeats: int


@dataclass(frozen=True, slots=True)
class LiveView:
    """The whole page in one value, stamped so a frozen poll is obvious."""

    running: tuple[RunningRow, ...] | None
    pending_count: int
    claimed_count: int
    queued: tuple[QueuedRow, ...]
    outcomes: tuple[OutcomeRow, ...]
    generated_at: dt.datetime

    @property
    def headline(self) -> str:
        """The page's finding: how many agents work now, or why the page cannot say."""
        if self.running is None:
            return "What runs now could not be read"
        if not self.running:
            return "No agent is working right now"
        return "1 agent is working" if len(self.running) == 1 else f"{len(self.running)} agents are working"

    @property
    def waiting_note(self) -> str:
        """How many tasks wait when more do than the list shows."""
        waiting = self.pending_count
        return f"the newest {len(self.queued)} of {waiting}" if waiting > len(self.queued) else ""


def build_live_view() -> LiveView:
    """Assemble the polled panels from bounded reads."""
    now = timezone.now()
    running = read_session_rows(lambda: _running(now), panel="Running")
    counts = Task.objects.status_counts((Task.Status.PENDING, Task.Status.CLAIMED))
    return LiveView(
        running=running,
        pending_count=counts.get(Task.Status.PENDING, 0),
        claimed_count=counts.get(Task.Status.CLAIMED, 0),
        queued=_queued(frozenset(row.task_id for row in running or ())),
        outcomes=_outcomes(),
        generated_at=now,
    )


def _running(now: dt.datetime) -> tuple[RunningRow, ...]:
    current_attempt = (
        TaskAttempt.objects.filter(task_id=OuterRef("pk"), started_at__gte=OuterRef("claimed_at"))
        .order_by("-pk")
        .values("pk")[:1]
    )
    tasks = list(
        Task.objects.active_claims()
        .select_related("ticket")
        .annotate(current_attempt_id=Subquery(current_attempt))
        .order_by("-claimed_at", "-pk")[:RUNNING_ROWS]
    )
    attempts = TaskAttempt.objects.only("lane", "model", "agent_session_id", "skills_loaded").in_bulk(
        task.current_attempt_id for task in tasks if task.current_attempt_id is not None
    )
    return tuple(_running_row(task, attempts.get(task.current_attempt_id), now) for task in tasks)


def _running_row(task: Task, attempt: TaskAttempt | None, now: dt.datetime) -> RunningRow:
    ticket = task.ticket
    skills, fault = skill_bundle(attempt) if attempt is not None else ((), False)
    started_at = work_started_at(task)
    return RunningRow(
        task_id=task.pk,
        ticket_id=ticket.pk,
        ticket_number=ticket.ticket_number,
        short_description=ticket_title(ticket),
        phase=task.phase,
        lane=str(attempt.lane) if attempt is not None else "",
        model=attempt.model if attempt is not None else "",
        agent_session_id=attempt.agent_session_id if attempt is not None else "",
        started_at=started_at,
        elapsed=humanize_duration((now - started_at).total_seconds()) if started_at else "",
        skills=skills,
        skills_fault=fault,
    )


def _queued(running: frozenset[int]) -> tuple[QueuedRow, ...]:
    tasks = (
        Task.objects.filter(status__in=(Task.Status.PENDING, Task.Status.CLAIMED))
        .exclude(pk__in=running)
        .select_related("ticket")
        .order_by("-pk")[:QUEUE_PREVIEW_ROWS]
    )
    return tuple(
        QueuedRow(
            task_id=task.pk,
            ticket_id=task.ticket_id,
            ticket_number=task.ticket.ticket_number if task.ticket_id else "",
            short_description=ticket_title(task.ticket) if task.ticket_id else "",
            phase=task.phase,
            status=str(task.status),
            claimed_by=task.claimed_by,
        )
        for task in tasks
    )


def _outcomes() -> tuple[OutcomeRow, ...]:
    attempts = (
        TaskAttempt.objects.filter(ended_at__isnull=False)
        .with_previous_end()
        .select_related("task", "task__ticket")
        .order_by("-ended_at", "-pk")[:LIVE_OUTCOME_ROWS]
    )
    return tuple(_outcome_row(attempt) for attempt in attempts)


def _outcome_row(attempt: TaskAttempt) -> OutcomeRow:
    ticket = attempt.task.ticket
    parked = attempt.error.startswith(PARK_ERROR_PREFIXES)
    return OutcomeRow(
        attempt_id=attempt.pk,
        ticket_id=ticket.pk if ticket else None,
        short_description=ticket_title(ticket) if ticket else "",
        ticket_number=ticket.ticket_number if ticket else "",
        phase=attempt.task.phase,
        outcome=attempt.get_outcome_display() if attempt.outcome else "",  # ty: ignore[unresolved-attribute]
        exit_code=attempt.exit_code,
        ended_at=attempt.ended_at,
        duration=_duration(attempt),
        parked=parked,
        park_repeats=attempt.park_repeats,
    )


def _duration(attempt: TaskAttempt) -> str:
    if attempt.ended_at is None:
        return ""
    return humanize_duration((attempt.ended_at - attempt.display_started_at).total_seconds())
