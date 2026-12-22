"""The ticket-detail drawer read model + the legal-transition set.

The actions menu offers ONLY the transitions django-fsm reports as legal from the
ticket's current state (``get_available_state_transitions`` — conditions honoured),
so an illegal move is never even rendered; the POST re-checks the same set before
calling the guarded model method. History and the lifecycle diagram reuse the
recorded ``TicketTransition`` rows and the diagram they draw.
"""

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Count, F, Prefetch, Window
from django.db.models.functions import RowNumber

from teatree.core.intake.queue_order import DueDate
from teatree.core.modelkit.due_date import due_now_annotation
from teatree.core.models.merge_void import MergeVoid
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_transition_labels import LADDER_TRANSITION_LABELS, TICKET_TRANSITION_LABELS
from teatree.core.models.transition import TicketTransition
from teatree.core.review.code_review_wording import ticket_state_label
from teatree.dash.issue_link import issue_link
from teatree.dash.selectors import BadgeSpec, PrChip, group_hue, group_slug, pr_chip, ticket_badges
from teatree.dash.skills import skill_bundle
from teatree.dash.task_actions import EnqueueButton, enqueue_buttons
from teatree.utils.humanize import humanize_duration

# How many of each history the drawer renders. A ticket the factory worked for weeks
# accumulates thousands of transitions and attempts, and rendering all of them
# produced a multi-megabyte drawer that the operator experienced as a card that does
# not open. Each panel keeps the MOST RECENT rows — the ones that answer "what is
# happening now" — and states the total it truncated from, so the cap is visible
# rather than a silent omission.
TRANSITION_ROWS = 50
TASK_ROWS = 20
ATTEMPT_ROWS = 10


@dataclass(frozen=True, slots=True)
class TransitionRow:
    from_state: str
    to_state: str
    triggered_by: str
    created_at: datetime
    session_label: str
    from_group: str
    to_group: str


@dataclass(frozen=True, slots=True)
class AttemptRow:
    """One :class:`TaskAttempt`'s recorded dispatch provenance (Tier 1 + 3).

    Display-only over columns the model carries: the Tier 1 usage set (model, cost,
    tokens, lane, outcome) plus the Tier 3 dispatch pins ``reasoning_effort`` and
    ``skills_loaded``. ``cost_usd`` is paired with ``cost_is_estimated`` so the
    drawer can mark a price-table guess distinctly from a reported figure (never a
    bare number, per the ask).
    """

    attempt_id: int
    model: str
    reasoning_effort: str
    skills_loaded: tuple[str, ...] | None
    #: An EMPTY ``skills_loaded`` on a agent dispatch is a fault, not an absence
    #: of information — the drawer must say so rather than render nothing.
    skills_fault: bool
    duration: str
    cost_usd: float | None
    cost_is_estimated: bool
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    num_turns: int | None
    lane: str
    outcome: str
    exit_code: int | None
    error: str
    error_fingerprint: str
    artifact_path: str
    launch_url: str
    agent_session_id: str

    @property
    def cost_display(self) -> str:
        return "" if self.cost_usd is None else f"{self.cost_usd:.4f}"


@dataclass(frozen=True, slots=True)
class TaskRow:
    task_id: int
    phase: str
    status: str
    claimed_by: str
    attempts: tuple[AttemptRow, ...] = ()
    attempts_total: int = 0


@dataclass(frozen=True, slots=True)
class SessionRow:
    session_id: int
    agent_id: str
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class TransitionChoice:
    name: str
    label: str
    main: bool


@dataclass(frozen=True, slots=True)
class TicketDetail:
    ticket_id: int
    number: str
    state: str
    state_label: str
    state_group: str
    role: str
    kind: str
    issue_url: str
    issue_href: str
    issue_ref: str
    short_description: str
    expedited: bool
    remote_missing: bool
    transitions: tuple[TransitionRow, ...]
    transitions_total: int
    mermaid: str
    available_transitions: tuple[TransitionChoice, ...]
    enqueue_buttons: tuple[EnqueueButton, ...]
    tasks: tuple[TaskRow, ...]
    tasks_total: int
    sessions: tuple[SessionRow, ...]
    pr_chips: tuple[PrChip, ...]
    scorecard: str = ""
    due: str = ""

    @property
    def badges(self) -> tuple[BadgeSpec, ...]:
        return (
            {"word": self.state_label, "hue": group_hue(self.state_group)},
            *ticket_badges(
                expedited=self.expedited, remote_missing=self.remote_missing, role=self.role, kind=self.kind
            ),
        )


def legal_transition_names(ticket: Ticket) -> tuple[str, ...]:
    """The transition names legal from the ticket's current state, django-fsm-introspected.

    Sorted and de-duplicated — the single source the drawer menu renders and the
    POST validates against, so the menu can never offer a move the model refuses.

    Evaluated defensively rather than via ``get_available_state_transitions()``:
    some guard conditions are hard gates that RAISE (e.g. the plan-artifact gate
    raises when no plan exists) instead of returning ``False``, which would abort
    the whole introspection. A raising condition simply means "not legal now".
    """
    current = str(ticket.state)
    names: set[str] = set()
    for transition in ticket.get_all_state_transitions():  # ty: ignore[unresolved-attribute]  # django-fsm dynamic method
        if str(transition.source) != current:
            continue
        try:
            if all(condition(ticket) for condition in transition.conditions):
                names.add(transition.name)
        except Exception:  # noqa: BLE001, S112 — a hard-gate condition that raises means "not legal now"
            continue
    return tuple(sorted(names))


def transition_choices(legal: tuple[str, ...]) -> tuple[TransitionChoice, ...]:
    """The legal transitions as the drawer offers them: ladder steps first, the earliest one main, then side moves."""
    main = next((name for name in LADDER_TRANSITION_LABELS if name in legal), None)
    return tuple(
        TransitionChoice(name, label, main=name == main)
        for name, label in TICKET_TRANSITION_LABELS.items()
        if name in legal
    )


def build_ticket_detail(ticket_id: int) -> TicketDetail:
    ticket = Ticket.objects.annotate(**due_now_annotation()).get(pk=ticket_id)
    issue_href, issue_ref = issue_link(ticket.issue_url)
    tasks, tasks_total = _tasks(ticket)
    transitions, transitions_total = _transitions(ticket_id)
    return TicketDetail(
        ticket_id=ticket.pk,
        number=ticket.ticket_number,
        state=str(ticket.state),
        state_label=ticket_state_label(ticket.state),
        state_group=group_slug(ticket.state),
        role=ticket.role,
        kind=ticket.kind,
        issue_url=ticket.issue_url,
        issue_href=issue_href,
        issue_ref=issue_ref,
        short_description=ticket_title(ticket),
        expedited=ticket.due_now,
        remote_missing=ticket.remote_missing,
        transitions=transitions,
        transitions_total=transitions_total,
        mermaid=TicketTransition.objects.lifecycle_diagram(ticket_id),
        available_transitions=transition_choices(legal_transition_names(ticket)),
        enqueue_buttons=enqueue_buttons(ticket),
        tasks=tasks,
        tasks_total=tasks_total,
        sessions=_sessions(ticket),
        pr_chips=_pr_chips(ticket_id),
        scorecard=str(((ticket.extra or {}).get("scorecard") or {}).get("line", "")),
        due=DueDate.text(ticket.extra),
    )


def _transitions(ticket_id: int) -> tuple[tuple[TransitionRow, ...], int]:
    """The most recent :data:`TRANSITION_ROWS` transitions, oldest-first, and the total."""
    history = TicketTransition.objects.filter(ticket_id=ticket_id)
    recent = history.select_related("session").order_by("-created_at", "-pk")[:TRANSITION_ROWS]
    rows = tuple(
        TransitionRow(
            from_state=row.from_state,
            to_state=row.to_state,
            triggered_by=row.triggered_by,
            created_at=row.created_at,
            session_label=str(row.session.agent_id) if row.session_id else "",
            from_group=group_slug(row.from_state),
            to_group=group_slug(row.to_state),
        )
        for row in reversed(recent)
    )
    return rows, history.count()


def _tasks(ticket: Ticket) -> tuple[tuple[TaskRow, ...], int]:
    """The most recent :data:`TASK_ROWS` tasks with their newest attempts, and the total.

    The attempt cap is a SQL window rather than a Python slice: a repair loop can
    leave one task carrying thousands of attempts, and a prefetch that fetches them
    all to render ten of them is the same unbounded read one level down.
    """
    newest_attempts = (
        TaskAttempt.objects.alias(rank=Window(RowNumber(), partition_by="task_id", order_by=F("pk").desc()))
        .filter(rank__lte=ATTEMPT_ROWS)
        .with_previous_end()
        .order_by("-pk")
    )
    owned = ticket.tasks  # Django reverse FK
    tasks = (
        owned.annotate(attempts_total=Count("attempts"))
        .order_by("-pk")
        .prefetch_related(Prefetch("attempts", queryset=newest_attempts))[:TASK_ROWS]
    )
    rows = tuple(
        TaskRow(
            task_id=task.pk,
            phase=task.phase,
            status=task.get_status_display(),
            claimed_by=task.claimed_by,
            attempts=tuple(_attempt_row(attempt) for attempt in task.attempts.all()),
            attempts_total=task.attempts_total,
        )
        for task in tasks
    )
    return rows, owned.count()


def _attempt_row(attempt: TaskAttempt) -> AttemptRow:
    skills, skills_fault = skill_bundle(attempt)
    return AttemptRow(
        attempt_id=attempt.pk,
        model=attempt.model,
        reasoning_effort=attempt.reasoning_effort,
        skills_loaded=skills,
        skills_fault=skills_fault,
        duration=_attempt_duration(attempt),
        cost_usd=attempt.cost_usd,
        cost_is_estimated=attempt.cost_is_estimated,
        input_tokens=attempt.input_tokens,
        output_tokens=attempt.output_tokens,
        cache_read_tokens=attempt.cache_read_tokens,
        cache_write_tokens=attempt.cache_write_tokens,
        num_turns=attempt.num_turns,
        lane=attempt.lane,
        outcome=attempt.get_outcome_display() if attempt.outcome else "",  # ty: ignore[unresolved-attribute]
        exit_code=attempt.exit_code,
        error=attempt.error,
        error_fingerprint=attempt.error_fingerprint,
        artifact_path=attempt.artifact_path,
        launch_url=attempt.launch_url,
        agent_session_id=attempt.agent_session_id,
    )


def _attempt_duration(attempt: TaskAttempt) -> str:
    if attempt.ended_at is None:
        return ""
    return humanize_duration((attempt.ended_at - attempt.display_started_at).total_seconds())


def _sessions(ticket: Ticket) -> tuple[SessionRow, ...]:
    return tuple(
        SessionRow(
            session_id=session.pk,
            agent_id=session.agent_id,
            started_at=session.started_at,
            ended_at=session.ended_at,
        )
        for session in ticket.sessions.order_by("-started_at")  # Django reverse FK
    )


def _pr_chips(ticket_id: int) -> tuple[PrChip, ...]:
    voided = MergeVoid.objects.voided_refs()
    return tuple(pr_chip(pr, voided) for pr in PullRequest.objects.filter(ticket_id=ticket_id).order_by("pk"))
