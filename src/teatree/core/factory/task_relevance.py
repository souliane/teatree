"""The one relevance rule for open tasks: the ticket's state still calls for the phase, and no newer twin is open.

The standing conversation row hosts every Slack request of a phase, each on its own task, so its open
tasks are separate requests and never twins of one another. The parts of a split ticket are separate slices, so
a part is never a twin of another task of its ticket.

The state x phase table is derived from the Ticket FSM's declared source states, the same source
``phase_eligible`` reads. It retires lifecycle phases: on a finished ticket, and on a shipped,
unmerged ticket whose state is strictly past every source state of the phase, except a merge fix round
and a rubric grading review, which serve that shipped PR. Planning is also past on a built ticket
(coded, tested, self-reviewed). ``enqueue_phase_task`` refuses a task this rule would retire at once. An author's fix
round and e2e task end on a finished ticket once it has no open merge request left. A phase the table
does not name is kept, and so is a review the self-review gate queued for one head of an open MR.
An e2e task is also irrelevant while its author ticket is TESTED with no open merge request: the evidence is
posted on that merge request, so the self-review and the shipping step come first.
A pending periodic loop task left unseated past :data:`LOOP_TASK_FRESHNESS` is irrelevant.
A ticket is superseded by :func:`superseded_reason` alone: never while it has a live pull request of its own.
:func:`irrelevance_reason` and :func:`relevant_q` answer the same question, per row and as a query.
"""

import operator
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import timedelta
from functools import reduce

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from teatree.core.managers_admission import ADMITTED_INFLIGHT_WINDOW, _unseated_q, on_its_own_merge_request_q
from teatree.core.modelkit.loop_runs import periodic_loop_kind, periodic_loop_q
from teatree.core.modelkit.phases import (
    CANONICAL_PHASES,
    E2E_PHASE,
    IMPLEMENTING_PHASES,
    LOOP_TASK_FRESHNESS,
    MERGE_FIX_ROUND_MARKER,
    phase_spellings,
)
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models import CriticVerdict, PullRequest, Task, Ticket
from teatree.core.models.coding_route import CODING_TRANSITIONS
from teatree.core.models.newest_task import newest_of
from teatree.core.models.review_checkout import GATE_REVIEW_REASON_PREFIX
from teatree.core.models.rubric_planning_rows import PLANNING_HOLD_MARKER
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_phase_disposition import REPLAN_MARKER, transition_source_states
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.models.ticket_wanted_record import SUPERSEDING, refusing_verdict, superseding_verdict_q
from teatree.utils.standing_conversation import STANDING_CONVERSATION_PREFIX

_State = Ticket.State
_Role = Ticket.Role

_AUTHOR_TRANSITIONS: Mapping[str, tuple[str, ...]] = {
    "scoping": ("scope",),
    "planning": ("plan",),
    "coding": CODING_TRANSITIONS,
    "testing": ("test",),
    "reviewing": ("review",),
    "shipping": ("ship",),
}
_SUPERSEDABLE_PHASES = frozenset(_AUTHOR_TRANSITIONS) | IMPLEMENTING_PHASES
_LIFECYCLE_TRANSITIONS: Mapping[str, Mapping[str, tuple[str, ...]]] = {
    _Role.AUTHOR: _AUTHOR_TRANSITIONS,
    _Role.REVIEWER: {**_AUTHOR_TRANSITIONS, "reviewing": ("mark_reviewed_externally", "mark_review_no_action")},
}
_FINISHED_STATES: Mapping[str, frozenset[str]] = {
    _Role.AUTHOR: frozenset(
        {_State.MERGED, _State.RETRO_RECORDED, _State.DELIVERED, _State.REVIEW_DELIVERED, _State.IGNORED}
    ),
    _Role.REVIEWER: frozenset({_State.MERGED, _State.RETRO_RECORDED, _State.DELIVERED, _State.IGNORED}),
}
_SHIPPED_UNMERGED_STATES: Mapping[str, tuple[str, ...]] = {
    _Role.AUTHOR: (_State.PR_OPENED, _State.REVIEW_REQUESTED),
    _Role.REVIEWER: (),
}
#: An author's fix round and its e2e evidence serve an open merge request, so they end with the ticket's last one.
_OPEN_MR_PHASES = ("debugging", E2E_PHASE)
_HOLD_KEPT_PHASE = "coding"
_GATE_KEPT_PHASE = "reviewing"
# A reviewing task queued to grade the acceptance rubric at a PR head starts its execution reason with this.
RUBRIC_GRADING_MARKER = "rubric-grading:"
RUBRIC_AMENDMENT_MARKER = "rubric-amendment:"
_GRADING_PHASE = "reviewing"
_PLANNING_PHASE = "planning"
E2E_WITHOUT_MR_REASON = (
    f"{SUPERSEDED_PREFIX}the ticket has no open merge request to post the e2e evidence on: "
    "open the merge request first: the shipping step comes before the e2e"
)


@dataclass(frozen=True, slots=True)
class IrrelevantCell:
    """One (role, state, phase) the table retires, and why; flags spare a held rework, a merge fix, a review."""

    role: str
    state: str
    phase: str
    reason: str
    kept_while_held: bool = False
    kept_for_merge_fix: bool = False
    kept_for_rubric_grading: bool = False
    kept_for_gate_review: bool = False
    kept_for_planning_hold: bool = False
    kept_for_replan: bool = False
    kept_for_live_pull_request: bool = False
    kept_for_review_of_its_merge_request: bool = False


def past_the_phase(state: str, phase: str) -> str:
    return f"the ticket is {state}, past the {phase} phase"


def _past_states(role: str, phase: str) -> tuple[str, ...]:
    order = list(_State.values)
    built = (
        sorted(Ticket.rework_source_states(), key=order.index)
        if role == _Role.AUTHOR and phase == _PLANNING_PHASE
        else ()
    )
    return (*built, *_SHIPPED_UNMERGED_STATES[role])


def _spared_by_a_live_pull_request(role: str, state: str, phase: str) -> bool:
    return role == _Role.AUTHOR and phase == _HOLD_KEPT_PHASE and state != _State.IGNORED


def _derive_cells() -> tuple[IrrelevantCell, ...]:
    order = list(_State.values)
    cells: list[IrrelevantCell] = []
    for role, transitions in _LIFECYCLE_TRANSITIONS.items():
        for phase, names in transitions.items():
            sources = set().union(*(transition_source_states(name) for name in names))
            last_source = max(order.index(state) for state in sources)
            cells.extend(
                IrrelevantCell(
                    role,
                    state,
                    phase,
                    _finished(state),
                    kept_for_merge_fix=phase == _HOLD_KEPT_PHASE and state == _State.IGNORED,
                    kept_for_live_pull_request=_spared_by_a_live_pull_request(role, state, phase),
                )
                for state in sorted(_FINISHED_STATES[role] - sources)
            )
            cells.extend(
                IrrelevantCell(
                    role,
                    state,
                    phase,
                    past_the_phase(state, phase),
                    kept_while_held=phase == _HOLD_KEPT_PHASE,
                    kept_for_merge_fix=phase == _HOLD_KEPT_PHASE,
                    kept_for_rubric_grading=phase == _GRADING_PHASE,
                    kept_for_gate_review=phase == _GATE_KEPT_PHASE,
                    kept_for_review_of_its_merge_request=role == _Role.AUTHOR and phase == _GATE_KEPT_PHASE,
                    kept_for_planning_hold=phase == _PLANNING_PHASE,
                    kept_for_replan=phase == _HOLD_KEPT_PHASE,
                    kept_for_live_pull_request=_spared_by_a_live_pull_request(role, state, phase),
                )
                for state in _past_states(role, phase)
                if order.index(state) > last_source
            )
    cells.extend(
        IrrelevantCell(_Role.AUTHOR, state, phase, _finished(state), kept_for_live_pull_request=True)
        for phase in _OPEN_MR_PHASES
        for state in sorted(_FINISHED_STATES[_Role.AUTHOR])
    )
    return tuple(cells)


def _finished(state: str) -> str:
    return f"{SUPERSEDED_PREFIX}the ticket is {state}; its work is finished"


IRRELEVANT_CELLS: tuple[IrrelevantCell, ...] = _derive_cells()
_CELL_INDEX: Mapping[tuple[str, str, str], IrrelevantCell] = {
    (cell.role, cell.state, cell.phase): cell for cell in IRRELEVANT_CELLS
}


def stored_phase_key(phase: str) -> str:
    """The canonical phase a stored spelling belongs to, matched exactly as ``phase__in`` matches it."""
    return next((canonical for canonical in CANONICAL_PHASES if phase in phase_spellings(canonical)), phase)


def _spellings(phase_key: str) -> tuple[str, ...]:
    return phase_spellings(phase_key) if phase_key in CANONICAL_PHASES else (phase_key,)


def _newer_siblings(statuses: Collection[str]) -> QuerySet[Task]:
    return Task.objects.filter(
        ticket_id=OuterRef("ticket_id"), status__in=statuses, pk__gt=OuterRef("pk"), part__isnull=True
    )


def state_irrelevance_reason(task: Task) -> str | None:
    """Why the ticket's state no longer calls for the open *task*'s phase, or ``None`` (a newer twin is not asked)."""
    if task.status not in Task.Status.active():
        return None
    ticket = task.ticket
    cell = _CELL_INDEX.get((ticket.role, ticket.state, stored_phase_key(task.phase)))
    if cell is None or _kept_by_ticket(cell, ticket) or _kept_by_reason(cell, task.execution_reason):
        return None
    if (
        cell.kept_for_review_of_its_merge_request
        and Task.objects.filter(on_its_own_merge_request_q(), pk=task.pk).exists()
    ):
        return None
    return cell.reason


def _kept_by_ticket(cell: IrrelevantCell, ticket: Ticket) -> bool:
    return (cell.kept_while_held and rework_held(ticket)) or (
        cell.kept_for_live_pull_request and has_open_merge_request(ticket)
    )


def _kept_by_reason(cell: IrrelevantCell, reason: str) -> bool:
    return (
        (cell.kept_for_merge_fix and MERGE_FIX_ROUND_MARKER in reason)
        or (cell.kept_for_rubric_grading and reason.startswith(RUBRIC_GRADING_MARKER))
        or (cell.kept_for_gate_review and GATE_REVIEW_REASON_PREFIX in reason)
        or (
            cell.kept_for_planning_hold
            and (PLANNING_HOLD_MARKER in reason or reason.startswith(RUBRIC_AMENDMENT_MARKER))
        )
        or (cell.kept_for_replan and REPLAN_MARKER in reason)
    )


def irrelevance_reason(task: Task) -> str | None:
    """Why the open *task* is no longer needed, or ``None`` when it is (a finished task is never judged)."""
    if (reason := state_irrelevance_reason(task)) is not None or task.status not in Task.Status.active():
        return reason
    if _awaits_a_merge_request(task):
        return E2E_WITHOUT_MR_REASON
    if stored_phase_key(task.phase) in _SUPERSEDABLE_PHASES and (
        superseded := superseded_reason(task.ticket, phase=task.phase)
    ):
        return superseded
    if (reason := _expired_loop_task_reason(task)) is not None:
        return reason
    if task.pk is None or task.ticket.is_standing_conversation():
        return None
    return _newer_sibling_reason(task)


def _newer_sibling_reason(task: Task) -> str | None:
    phase_key = stored_phase_key(task.phase)
    newer = newest_of(
        Task.objects.filter(
            ticket_id=task.ticket_id,
            status__in=Task.Status.active(),
            pk__gt=task.pk,
            phase__in=_spellings(phase_key),
            part__isnull=True,
        ).filter(~Exists(Task.objects.filter(pk=task.pk, part__isnull=False)))
    )
    return (
        None
        if newer is None
        else f"{SUPERSEDED_PREFIX}task {newer.pk} is the newer open {phase_key} task of this ticket"
    )


def superseded_reason(ticket: Ticket, *, phase: str = "") -> str | None:
    """Why *ticket*'s work is superseded, or ``None``; a live pull request of its own always keeps it."""
    if ticket.is_standing_conversation() or (ticket.role == _Role.AUTHOR and has_open_merge_request(ticket)):
        return None
    if (holder := _duplicate_holder(ticket)) is not None and (
        ticket.role == _Role.AUTHOR or stored_phase_key(phase) in IMPLEMENTING_PHASES
    ):
        return (
            f"{SUPERSEDED_PREFIX}duplicate of ticket {holder}: ticket {holder} holds {ticket.issue_url}, "
            f"so its work goes on ticket {holder}"
        )
    verdict = refusing_verdict(ticket)
    if ticket.role != _Role.AUTHOR or verdict is None or verdict.verdict not in SUPERSEDING:
        return None
    return f"{SUPERSEDED_PREFIX}{verdict.label} ({verdict.reason}), with no live pull request of its own"


def _duplicate_holder(ticket: Ticket) -> int | None:
    if not ticket.issue_url:
        return None
    holders = PullRequest.objects.filter(url__iexact=ticket.issue_url, ticket__role=_Role.AUTHOR).exclude(
        ticket_id=ticket.pk
    )
    return holders.order_by("ticket_id").values_list("ticket_id", flat=True).first()


def _live_pull_request_q() -> Q:
    return Q(Exists(PullRequest.objects.open_of(OuterRef("ticket_id"))))


def _superseded_q() -> Q:
    author = Q(ticket__role=_Role.AUTHOR)
    held_elsewhere = PullRequest.objects.filter(
        url__iexact=OuterRef("ticket__issue_url"), ticket__role=_Role.AUTHOR
    ).exclude(ticket_id=OuterRef("ticket_id"))
    implementing = Q(phase__in=[spelling for phase in IMPLEMENTING_PHASES for spelling in _spellings(phase)])
    duplicate = ~Q(ticket__issue_url="") & Q(Exists(held_elsewhere)) & (author | implementing)
    judged = Ticket.objects.filter(superseding_verdict_q(), pk=OuterRef("ticket_id"))
    verdict = author & Q(Exists(judged))
    supersedable = Q(phase__in=[spelling for phase in _SUPERSEDABLE_PHASES for spelling in _spellings(phase)])
    standing = Q(ticket__issue_url__startswith=STANDING_CONVERSATION_PREFIX)
    return supersedable & ~standing & ~(author & _live_pull_request_q()) & (duplicate | verdict)


def _expired_loop_task_reason(task: Task) -> str | None:
    now = timezone.now()
    if not (
        task.pk is not None
        and task.status == Task.Status.PENDING
        and task.created_at <= now - LOOP_TASK_FRESHNESS
        and (task.admitted_at is None or task.admitted_at <= now - ADMITTED_INFLIGHT_WINDOW)
        and periodic_loop_kind(task.phase) is not None
    ):
        return None
    waited = (now - task.created_at) // timedelta(hours=1)
    window = LOOP_TASK_FRESHNESS // timedelta(hours=1)
    return (
        f"{SUPERSEDED_PREFIX}the {task.phase} loop task waited {waited} h unseated, past its "
        f"{window} h freshness window; its loop queues a fresh run"
    )


def _expired_loop_task_q() -> Q:
    now = timezone.now()
    return Q(
        _unseated_q(now),
        periodic_loop_q(),
        status=Task.Status.PENDING,
        created_at__lte=now - LOOP_TASK_FRESHNESS,
    )


def _awaits_a_merge_request(task: Task) -> bool:
    ticket = task.ticket
    return (
        stored_phase_key(task.phase) == E2E_PHASE
        and ticket.role == _Role.AUTHOR
        and ticket.state == _State.TESTED
        and not has_open_merge_request(ticket)
    )


def _awaits_a_merge_request_q() -> Q:
    open_mr = PullRequest.objects.open_of(OuterRef("ticket_id"))
    return Q(ticket__role=_Role.AUTHOR, ticket__state=_State.TESTED, phase__in=_spellings(E2E_PHASE)) & ~Q(
        Exists(open_mr)
    )


def _not_a_kept_review() -> Q:
    return ~Q(execution_reason__startswith=RUBRIC_GRADING_MARKER)


def _table_q(held_ticket_ids: Collection[int]) -> Q:
    return reduce(
        operator.or_,
        (
            Q(ticket__role=cell.role, ticket__state=cell.state, phase__in=_spellings(cell.phase))
            & (~Q(ticket_id__in=held_ticket_ids) if cell.kept_while_held else Q())
            & (~Q(execution_reason__contains=MERGE_FIX_ROUND_MARKER) if cell.kept_for_merge_fix else Q())
            & (_not_a_kept_review() if cell.kept_for_rubric_grading else Q())
            & (~Q(execution_reason__contains=GATE_REVIEW_REASON_PREFIX) if cell.kept_for_gate_review else Q())
            & (
                ~Q(execution_reason__contains=PLANNING_HOLD_MARKER)
                & ~Q(execution_reason__startswith=RUBRIC_AMENDMENT_MARKER)
                if cell.kept_for_planning_hold
                else Q()
            )
            & (~Q(execution_reason__contains=REPLAN_MARKER) if cell.kept_for_replan else Q())
            & (~_live_pull_request_q() if cell.kept_for_live_pull_request else Q())
            & (~on_its_own_merge_request_q() if cell.kept_for_review_of_its_merge_request else Q())
            for cell in IRRELEVANT_CELLS
        ),
    )


TOOK_OVER = frozenset({Task.Status.CLAIMED, Task.Status.COMPLETED})


def newer_twin_q(statuses: Collection[str]) -> Q:
    """The rows a newer task of the same ticket and phase (any spelling) in one of *statuses* stands behind."""
    aliased = sorted(set().union(*(phase_spellings(canonical) for canonical in CANONICAL_PHASES)))
    per_alias_group = (
        Q(
            Exists(_newer_siblings(statuses).filter(phase__in=phase_spellings(canonical))),
            phase__in=phase_spellings(canonical),
        )
        for canonical in sorted(CANONICAL_PHASES)
    )
    unaliased = Q(Exists(_newer_siblings(statuses).filter(phase=OuterRef("phase")))) & ~Q(phase__in=aliased)
    standing = Q(ticket__issue_url__startswith=STANDING_CONVERSATION_PREFIX)
    return reduce(operator.or_, per_alias_group, unaliased) & ~standing & Q(part__isnull=True)


def relevant_q(*, held_ticket_ids: Collection[int] = ()) -> Q:
    """The rows :func:`irrelevance_reason` answers ``None`` for; *held_ticket_ids* are the open rework holds."""
    open_task = Q(status__in=Task.Status.active())
    irrelevant = (
        _table_q(held_ticket_ids)
        | _superseded_q()
        | newer_twin_q(Task.Status.active())
        | _awaits_a_merge_request_q()
        | _expired_loop_task_q()
    )
    return ~open_task | ~irrelevant


def rework_held(ticket: Ticket) -> bool:
    """Whether a hold still asks the ticket for a fix round: its self-review, or the merge critic's newest verdict."""
    if SelfReview.open_hold_for(ticket) is not None:
        return True
    merge_verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge")
    return merge_verdict is not None and bool(merge_verdict.failed_items())


def held_ticket_ids() -> frozenset[int]:
    """The tickets an open coding task may still serve past shipping because a hold asks for its rework."""
    held_cells = [cell for cell in IRRELEVANT_CELLS if cell.kept_while_held]
    candidates = Ticket.objects.filter(
        reduce(operator.or_, (Q(role=cell.role, state=cell.state) for cell in held_cells)),
        tasks__status__in=Task.Status.active(),
        tasks__phase__in=_spellings(_HOLD_KEPT_PHASE),
    ).distinct()
    return frozenset(ticket.pk for ticket in candidates if rework_held(ticket))


def irrelevant_open_tasks() -> QuerySet[Task]:
    return Task.objects.filter(status__in=Task.Status.active()).exclude(relevant_q(held_ticket_ids=held_ticket_ids()))
