"""Tickets grouped by FSM state, as the board shows them.

The board axis is ``Ticket.state`` — the lifecycle position — never the task/queue
axis (tasks appear only as card badges). Every other panel reads through
``operational_health`` / ``loops.live``; nothing but ``build_kanban_columns`` queries
ticket state for the board. The column set is a module constant a conformance test pins against the FSM
enum, so a future ``Ticket.State`` value cannot silently drop off the board.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar

from django.db.models import Count, Max, QuerySet
from django.utils import timezone

from teatree.core.forge_url import loop_anchor_q
from teatree.core.gates.reap_protection import tickets_in_use
from teatree.core.modelkit.phase_words import phase_words
from teatree.core.modelkit.task_failure_taxonomy import STALE_ERROR_AFTER, FailureKind, is_environmental
from teatree.core.models.merge_void import MergeVoid, VoidedRefs
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_external_review import settled_reviews
from teatree.core.models.transition import TicketTransition
from teatree.core.review.code_review_wording import ticket_state_label
from teatree.core.review.pr_inventory import duration_parts
from teatree.dash.board_column import board_column, forge_unread, with_board_column
from teatree.dash.issue_link import issue_link
from teatree.dash.task_actions import EnqueueButton, board_enqueue_buttons, pending_phase_tasks_by_ticket
from teatree.url_classify import pr_ref

State = Ticket.State

# The four visual groupings (lifecycle order). The union of every grouped state
# plus the toggle-hidden set equals ``Ticket.State`` exactly — pinned by
# ``test_kanban_conformance``. A card keeps its own state sub-column within a
# group; the grouping is purely visual.
COLUMN_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Backlog", (State.NOT_STARTED, State.SCOPED)),
    ("Building", (State.WORK_STARTED, State.PLAN_RECORDED, State.CODED, State.TESTED)),
    ("Reviewing", (State.SELF_REVIEWED, State.PR_OPENED, State.REVIEW_REQUESTED)),
    ("Landed", (State.MERGED, State.RETRO_RECORDED, State.DELIVERED)),
)
# Non-actionable states hidden by default behind the board's toggle: ON_HOLD (set aside until released),
# IGNORED (abandoned) and REVIEW_DELIVERED (reviewer finished cold-reviewing a PR).
HIDDEN_STATES: tuple[str, ...] = (State.ON_HOLD, State.IGNORED, State.REVIEW_DELIVERED)

BOARD_PAGE_SIZE = 10

# Work ended on purpose; a stale plan is not among them because its ticket still waits for a replan.
RETIRED_KINDS: frozenset[str] = frozenset({FailureKind.CANCELLED, FailureKind.SUPERSEDED})

# Every column the board renders, in lifecycle order (excludes HIDDEN_STATES).
BOARD_COLUMNS: tuple[str, ...] = tuple(state for _group, states in COLUMN_GROUPS for state in states)

# state -> group slug (backlog/building/reviewing/landed/ignored), the ONE mapping
# behind the FSM-rail hue language: column tops, the rail, and the drawer's
# transition-history + current-state chip all colour by it, so board, diagram and
# history speak one hue set. Derived from COLUMN_GROUPS so it cannot drift.
_GROUP_SLUG_BY_STATE: dict[str, str] = {state: name.lower() for name, states in COLUMN_GROUPS for state in states}


def group_slug(state: str) -> str:
    """The FSM-rail group slug a state belongs to (IGNORED / unknown -> ``ignored``)."""
    return _GROUP_SLUG_BY_STATE.get(str(state), "ignored")


_GROUP_HUE_BY_SLUG: dict[str, int] = {name.lower(): hue for hue, (name, _states) in enumerate(COLUMN_GROUPS, start=1)}


def group_hue(slug: str) -> int:
    """The ac-ui category hue (1-4) of a lifecycle group slug; a hidden state has none."""
    return _GROUP_HUE_BY_SLUG.get(str(slug).lower(), 0)


type BadgeSpec = dict[str, object]


def ticket_badges(*, expedited: bool, remote_missing: bool, role: str, kind: str) -> tuple[BadgeSpec, ...]:
    """A ticket's own labels for ``ac_badge``, the same on its card and in its side panel."""
    return tuple(
        spec
        for shown, spec in (
            (expedited, {"word": "Urgent", "tone": "warn"}),
            (remote_missing, {"word": "Issue not found", "tone": "danger"}),
            (role == Ticket.Role.REVIEWER, {"word": "A colleague's"}),
            (kind not in {"", Ticket.Kind.FEATURE}, {"word": str(kind).replace("_", " ").capitalize()}),
        )
        if shown
    )


@dataclass(frozen=True, slots=True)
class PrChip:
    """One PR on a card or in the drawer: where it is, and what state it is in.

    ``state`` is the raw FSM value, carried so the template can key styling on it —
    an open, a merged and a closed PR must not render as three identical chips.
    ``label`` is what a reader sees: the model's own human label, because the raw
    value is an underscored slug (``review_requested``) that reads as debug output.
    """

    url: str
    repo: str
    iid: str
    state: str
    label: str = ""


def pr_chip(pr: PullRequest, voided: VoidedRefs) -> PrChip:
    """The chip for one ``PullRequest`` row — the single builder both surfaces use.

    The label falls back to the raw value for a state the choices no longer name,
    so a row written by an older schema renders as itself rather than as blank.
    """
    if pr_ref(pr.url) in voided:
        return PrChip(url=pr.url, repo=pr.repo, iid=pr.iid, state="voided", label="Merge voided")
    return PrChip(
        url=pr.url,
        repo=pr.repo,
        iid=pr.iid,
        state=str(pr.state),
        label=PullRequest.State(pr.state).label if pr.state in PullRequest.State.values else str(pr.state),
    )


@dataclass(frozen=True, slots=True)
class KanbanCard:
    ticket_id: int
    number: str
    short_description: str
    issue_url: str
    issue_href: str
    issue_ref: str
    role: str
    kind: str
    expedited: bool
    remote_missing: bool
    active: bool
    active_phase: str
    claimed_by: str
    last_error: str
    dwell: str
    # The NAMED cause behind ``last_error``. A card used to render a cause-less
    # error chip, so a genuine review defect and a lost lease looked identical;
    # ``failure_environmental`` is what lets the chip say which of the two it is.
    failure_kind: str = ""
    failure_kind_label: str = ""
    failure_environmental: bool = False
    # A cancel or a supersede retires work on purpose: shown as a neutral note, never as an error.
    failure_retired: bool = False
    # The FSM state's label when the forge lifted the card into a later column, else empty.
    fsm_state_label: str = ""
    # No definite forge answer recently: the column is the last known state, not a confirmed one.
    forge_unread: bool = False
    pr_chips: tuple[PrChip, ...] = ()
    enqueue_buttons: tuple[EnqueueButton, ...] = ()

    @property
    def title(self) -> str:
        return self.short_description or "Ticket without a title"

    @property
    def badges(self) -> tuple[BadgeSpec, ...]:
        lagging = "It stands here because its pull request is open; the ticket's own record follows."
        unread = (
            "The issue tracker gave no clear answer in the last two hours. This column is the last known state; "
            "it is read again within the hour."
        )
        return (
            *([{"word": "An agent works on it", "tone": "info", "glyph": False}] if self.active else []),
            *ticket_badges(
                expedited=self.expedited, remote_missing=self.remote_missing, role=self.role, kind=self.kind
            ),
            *([{"word": f"Recorded as: {self.fsm_state_label}", "title": lagging}] if self.fsm_state_label else []),
            *([{"word": "May be out of date", "title": unread}] if self.forge_unread else []),
        )

    @property
    def facts(self) -> tuple[tuple[str, str], ...]:
        now = phase_words(self.active_phase) if self.active_phase else ""
        return tuple((label, value) for label, value in (("Now:", now), ("In this column for", self.dwell)) if value)


#: What each lifecycle state MEANS, surfaced as the column's tooltip. The labels
#: alone do not say what a state represents or why it sits where it does — and the
#: two places the order surprises a reader (work starts BEFORE the plan is
#: recorded; the author's own review comes BEFORE shipping, peer review after) are
#: exactly the ones that need saying out loud.
STATE_MEANINGS: dict[str, str] = {
    State.NOT_STARTED: "Admitted to the board. Nothing claimed it yet.",
    State.SCOPED: "Scope agreed — what is in and out is settled.",
    State.WORK_STARTED: (
        "Someone picked it up and a worktree exists. Comes BEFORE the plan: "
        "the plan is recorded from the work, not ahead of it."
    ),
    State.PLAN_RECORDED: "A PlanArtifact is recorded. The plan() transition refuses without one.",
    State.CODED: "The change is written and committed on its branch.",
    State.TESTED: "Its tests pass — the broader CI/QA run, not just the author's own.",
    State.SELF_REVIEWED: (
        "The AUTHOR's own pre-ship review is done. This is not peer review; that is 'In peer review', after shipping."
    ),
    State.PR_OPENED: "A pull/merge request exists on the target branch.",
    State.REVIEW_REQUESTED: "Review was REQUESTED from someone else and is outstanding.",
    State.MERGED: "The PR is merged into its target branch.",
    State.RETRO_RECORDED: "A retro extracted the lessons and turned them into enforcement.",
    State.DELIVERED: "Done and confirmed on the surface that matters.",
    State.REVIEW_DELIVERED: (
        "A review this factory performed on someone else's PR has been posted. Terminal for a reviewer ticket."
    ),
    State.IGNORED: "Abandoned on purpose. Kept for the audit trail, never worked.",
    State.ON_HOLD: "Set aside by an admin. Nothing works on it or asks about it until they release it.",
}


@dataclass(frozen=True, slots=True)
class KanbanColumn:
    state: str
    label: str
    cards: tuple[KanbanCard, ...]
    total_count: int | None = None
    page: int = 0
    next_url: str = ""
    prev_url: str = ""
    collapsed: bool = False

    @property
    def count(self) -> int:
        return self.total_count if self.total_count is not None else len(self.cards)

    @property
    def page_size(self) -> int:
        return BOARD_PAGE_SIZE

    @property
    def has_next_page(self) -> bool:
        return (self.page + 1) * BOARD_PAGE_SIZE < self.count

    @property
    def meaning(self) -> str:
        return STATE_MEANINGS.get(self.state, "")


@dataclass(frozen=True, slots=True)
class KanbanGroup:
    name: str
    columns: tuple[KanbanColumn, ...]

    @property
    def hue(self) -> int:
        return group_hue(self.name)


@dataclass(frozen=True, slots=True)
class KanbanBoard:
    groups: tuple[KanbanGroup, ...]
    include_ignored: bool
    hidden: tuple[KanbanColumn, ...] = ()

    @property
    def total(self) -> int:
        shown = sum(column.count for group in self.groups for column in group.columns)
        return shown + sum(column.count for column in self.hidden)


@dataclass(frozen=True, slots=True)
class BoardFilters:
    role: str = ""
    kind: str = ""
    text: str = ""
    include_ignored: bool = False
    focus_id: int = 0
    pages: Mapping[str, int] = field(default_factory=dict)

    role_options: ClassVar[tuple[tuple[str, str], ...]] = (
        ("", "anyone's"),
        ("author", "ours"),
        ("reviewer", "a colleague's"),
    )
    kind_options: ClassVar[tuple[tuple[str, str], ...]] = (("", "any kind"), ("feature", "feature"), ("fix", "fix"))

    def tickets(self) -> QuerySet[Ticket]:
        columns = (*BOARD_COLUMNS, *HIDDEN_STATES) if self.include_ignored else BOARD_COLUMNS
        qs = Ticket.objects.filter(state__in=columns).exclude(loop_anchor_q("issue_url") | settled_reviews())
        if self.focus_id:
            qs = qs.filter(pk=self.focus_id)
        if self.role:
            qs = qs.filter(role=self.role)
        if self.kind:
            qs = qs.filter(kind=self.kind)
        if self.text:
            qs = qs.filter(short_description__icontains=self.text) | qs.filter(issue_url__icontains=self.text)
        return qs


@dataclass(frozen=True, slots=True)
class _CardContext:
    """The bulk-fetched per-ticket signals a card renders, keyed by ticket id."""

    active_ticket_ids: set[int] = field(default_factory=set)
    active_phase: dict[int, str] = field(default_factory=dict)
    claimed_by: dict[int, str] = field(default_factory=dict)
    last_error: dict[int, str] = field(default_factory=dict)
    failure_kind: dict[int, str] = field(default_factory=dict)
    latest_transition_at: dict[int, datetime] = field(default_factory=dict)
    requests: dict[int, list[PullRequest]] = field(default_factory=dict)
    voided: VoidedRefs = field(default_factory=lambda: VoidedRefs(()))
    queued_phases: dict[int, dict[str, int]] = field(default_factory=dict)


def build_kanban_columns(filters: BoardFilters | None = None) -> KanbanBoard:
    """Group the ticket set into FSM-state columns with per-card badge signals.

    Read-only: it issues ORM reads only and never touches the FSM. Each column is
    counted in the database and only its requested page of cards is fetched, then
    every per-ticket badge (active-work dot, active phase / claimed-by, last task
    error, dwell-in-column, PR chips) is bulk-fetched once for those cards rather
    than per card, so the render is a small fixed number of queries.
    """
    active = filters or BoardFilters()
    tickets = with_board_column(active.tickets())
    totals = {
        str(state): total for state, total in tickets.order_by().values_list("board_column").annotate(total=Count("pk"))
    }
    pages = {state: clamped_page(active.pages.get(state, 0), total) for state, total in totals.items()}
    page_tickets = _page_tickets(tickets, totals, pages)
    context = _card_context([t.pk for t in page_tickets])

    by_state: dict[str, list[KanbanCard]] = {state: [] for state in (*BOARD_COLUMNS, *HIDDEN_STATES)}
    for ticket in page_tickets:
        by_state.setdefault(board_column(ticket), []).append(_card(ticket, context))

    def column(state: str) -> KanbanColumn:
        return KanbanColumn(
            state=state,
            label=ticket_state_label(state),
            cards=tuple(by_state[state]),
            total_count=totals.get(state, 0),
            page=pages.get(state, 0),
        )

    groups = tuple(
        KanbanGroup(name=name, columns=tuple(column(state) for state in states)) for name, states in COLUMN_GROUPS
    )
    hidden = tuple(column(state) for state in HIDDEN_STATES) if active.include_ignored else ()
    return KanbanBoard(groups=groups, include_ignored=active.include_ignored, hidden=hidden)


def clamped_page(page: int, total: int) -> int:
    return max(0, min(page, (total - 1) // BOARD_PAGE_SIZE)) if total else 0


def _page_tickets(tickets: QuerySet[Ticket], totals: Mapping[str, int], pages: Mapping[str, int]) -> list[Ticket]:
    whole = [state for state, total in totals.items() if total <= BOARD_PAGE_SIZE]
    rows = list(tickets.filter(board_column__in=whole).order_by("-id"))
    for state in totals.keys() - set(whole):
        start = pages[state] * BOARD_PAGE_SIZE
        rows.extend(tickets.filter(board_column=state).order_by("-id")[start : start + BOARD_PAGE_SIZE])
    return rows


def _card_context(ticket_ids: list[int]) -> _CardContext:
    if not ticket_ids:
        return _CardContext()
    # One fetch feeds both maps so the chip's TEXT and its NAMED KIND can never
    # disagree about which attempt they describe.
    failures = last_failure_by_ticket(ticket_ids)
    phases, claims = _active_tasks(ticket_ids)
    return _CardContext(
        active_ticket_ids=tickets_in_use(ticket_ids),
        active_phase=phases,
        claimed_by=claims,
        last_error={ticket_id: error for ticket_id, (error, _) in failures.items()},
        failure_kind={ticket_id: kind for ticket_id, (_, kind) in failures.items()},
        latest_transition_at=_latest_transition_at(ticket_ids),
        requests=_requests_by_ticket(ticket_ids),
        voided=MergeVoid.objects.voided_refs(),
        queued_phases=pending_phase_tasks_by_ticket(ticket_ids),
    )


def _active_tasks(ticket_ids: list[int]) -> tuple[dict[int, str], dict[int, str]]:
    rows = (
        Task.objects.filter(ticket_id__in=ticket_ids, status__in=Task.Status.active())
        .order_by("ticket_id", "-pk")
        .values_list("ticket_id", "phase", "status", "claimed_by")
    )
    phases: dict[int, str] = {}
    claimed: dict[int, str] = {}
    for ticket_id, phase, status, actor in rows:
        phases.setdefault(ticket_id, phase)
        if status == Task.Status.CLAIMED and actor:
            claimed.setdefault(ticket_id, actor)
    return phases, claimed


def last_failure_by_ticket(ticket_ids: list[int]) -> dict[int, tuple[str, str]]:
    """Per ticket, the latest attempt's ``(error, failure_kind)`` — empty when it did not fail.

    The NAMED kind travels with the error text so the card can say what KIND of
    failure it is showing, rather than rendering a cause-less error chip an operator
    cannot tell apart from a genuine review defect.

    Take the LATEST attempt per ticket (regardless of error), then keep its error only if
    that most-recent attempt carries one. Filtering to ``error__gt=""`` first would surface
    a stale error from an old failed attempt even after a later attempt succeeded — a
    recovered/shipped ticket still rendered red on the board.
    """
    latest_pks = (
        TaskAttempt.objects.effective()
        .filter(task__ticket_id__in=ticket_ids)
        .values("task__ticket_id")
        .annotate(latest_pk=Max("pk"))
        .values_list("latest_pk", flat=True)
    )
    attempts = list(
        TaskAttempt.objects.filter(
            pk__in=list(latest_pks),
            started_at__gte=timezone.now() - STALE_ERROR_AFTER,
        )
        .select_related("task")
        .only("task", "error", "failure_kind", "task__ticket", "task__phase")
    )
    cancelled = [attempt for attempt in attempts if attempt.failure_kind == FailureKind.CANCELLED]
    latest_tasks = {
        (row["ticket_id"], row["phase"]): row["latest_pk"]
        for row in Task.objects.filter(
            ticket_id__in=[attempt.task.ticket_id for attempt in cancelled],
            phase__in=[attempt.task.phase for attempt in cancelled],
        )
        .values("ticket_id", "phase")
        .annotate(latest_pk=Max("pk"))
    }
    return {
        attempt.task.ticket_id: (attempt.error, attempt.failure_kind)
        for attempt in attempts
        if attempt.error
        and not (
            attempt.failure_kind == FailureKind.CANCELLED
            and latest_tasks.get((attempt.task.ticket_id, attempt.task.phase), 0) > attempt.task_id
        )
    }


def _latest_transition_at(ticket_ids: list[int]) -> dict[int, datetime]:
    rows = (
        TicketTransition.objects.filter(ticket_id__in=ticket_ids)
        .values("ticket_id")
        .annotate(latest=Max("created_at"))
        .values_list("ticket_id", "latest")
    )
    return dict(rows)


def _requests_by_ticket(ticket_ids: list[int]) -> dict[int, list[PullRequest]]:
    requests: dict[int, list[PullRequest]] = {}
    for pr in PullRequest.objects.filter(ticket_id__in=ticket_ids).order_by("ticket_id", "pk"):
        requests.setdefault(pr.ticket_id, []).append(pr)
    return requests


def _card(ticket: Ticket, context: _CardContext) -> KanbanCard:
    issue_href, issue_ref = issue_link(ticket.issue_url)
    requests = context.requests.get(ticket.pk, [])
    return KanbanCard(
        ticket_id=ticket.pk,
        number=ticket.ticket_number,
        short_description=ticket_title(ticket),
        issue_url=ticket.issue_url,
        issue_href=issue_href,
        issue_ref=issue_ref,
        role=ticket.role,
        kind=ticket.kind,
        expedited=ticket.due_now,
        remote_missing=ticket.remote_missing,
        active=ticket.pk in context.active_ticket_ids,
        active_phase=context.active_phase.get(ticket.pk, ""),
        claimed_by=context.claimed_by.get(ticket.pk, ""),
        last_error=context.last_error.get(ticket.pk, ""),
        failure_kind=(kind := context.failure_kind.get(ticket.pk, "")),
        failure_kind_label=FailureKind(kind).label if kind else "",
        failure_environmental=is_environmental(kind),
        failure_retired=kind in RETIRED_KINDS,
        fsm_state_label=ticket_state_label(ticket.state) if board_column(ticket) != ticket.state else "",
        forge_unread=forge_unread(ticket, requests),
        dwell=_dwell(context.latest_transition_at.get(ticket.pk)),
        pr_chips=tuple(pr_chip(pr, context.voided) for pr in requests),
        enqueue_buttons=board_enqueue_buttons(context.queued_phases.get(ticket.pk, {}), ticket=ticket),
    )


def _dwell(latest_transition_at: datetime | None) -> str:
    parts = duration_parts(latest_transition_at, timezone.now())
    if parts is None:
        return ""
    days, hours, minutes = parts
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes == 0:
        return "< 1 min"
    return f"{minutes} min"


def all_column_states() -> Iterable[str]:
    """Every state the board can render — the four groups plus the hidden set.

    The conformance test asserts this equals ``Ticket.State`` so no FSM state
    can silently vanish from the board.
    """
    return (*BOARD_COLUMNS, *HIDDEN_STATES)
