"""The operator's entries to the one mint: ``tasks create``, the dashboard and the recovery enqueues.

:func:`enqueue_phase_task` answers with the mint's row, the one in flight included, as the schedulers do.
:func:`enqueue_phase_task_once` refuses unless a task was created, naming the twin, so a repeated
command or a double-clicked button reports instead of queueing.
"""

import logging
from typing import TYPE_CHECKING, cast

from django.db import transaction

from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.loop_runs import periodic_loop_kind
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import is_coordinating, normalize_phase
from teatree.core.modelkit.review_state import reviewed_head
from teatree.core.models.coding_route import coding_route
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.plan_decision import opens_an_own_mr_fix_round
from teatree.core.models.review_target import review_target_for_ticket
from teatree.core.models.task import Task
from teatree.core.models.task_phase_disposition import transition_source_states
from teatree.core.models.ticket import Ticket
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from teatree.core.modelkit.forge_readability import LiveHeadRead
    from teatree.core.models.task_mint_result import MintResult

logger = logging.getLogger(__name__)


class TaskEnqueueError(ValueError):
    """A refused enqueue — a blank phase or reason, or a reason only the fix-round gate writes."""


class DuplicatePhaseTaskError(TaskEnqueueError):
    """A task in flight, or a finished one with the same input, already answers for this ticket and phase."""


def _mint(  # noqa: PLR0913  # gate-relax[complexity_suppression]: the columns of the task it mints and one refusal switch.
    ticket: Ticket,
    *,
    phase: str,
    reason: str,
    agent_id: str,
    refuse_completed_input: bool = False,
    loop_duty: str = "",
) -> "MintResult":
    if not phase.strip():
        msg = "phase is required (scoping, coding, testing, reviewing, or shipping)."
        raise TaskEnqueueError(msg)
    if not reason.strip():
        msg = "a non-blank reason is required — it is the prompt body the worker receives."
        raise TaskEnqueueError(msg)
    if is_coordinating(phase):
        msg = "the coordinating phase starts only from the owner's own Slack message, never from a task create."
        raise TaskEnqueueError(msg)
    if opens_an_own_mr_fix_round(reason):
        msg = "only the factory's own merge request fix round may open its reason with that marker."
        raise TaskEnqueueError(msg)
    if loop_duty:
        periodic_loop_kind(phase, loop_duty)
    candidate = Task(ticket=ticket, phase=phase, execution_reason=reason, loop_duty=loop_duty)
    head = _unrecorded_review_head(candidate)
    with transaction.atomic():
        if head:
            _aim_unless_recorded(ticket, head)
        minted = cast(
            "MintResult",
            get_resolver("mint_task")(
                candidate,
                open_session=lambda: ticket.resolve_phase_session(agent_id=agent_id),
                refuse_completed_input=refuse_completed_input,
            ),
        )
        if head and minted.outcome != "created":
            # The head goes only with a task this order creates: a twin answers as its own mint left it.
            transaction.set_rollback(True)
    get_resolver(RULE_DECIDED)("task_goal", reason, minted.task, created=minted.outcome == "created")
    return minted


def _aim_unless_recorded(ticket: Ticket, head: str) -> None:
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if not reviewed_head(locked.extra):
            locked.admit_review_at(head)


def _unrecorded_review_head(candidate: Task) -> str:
    """The live head a hand-ordered review is aimed at, ``""`` when a head is recorded or a task in flight answers."""
    ticket = candidate.ticket
    if ticket.role != Ticket.Role.REVIEWER or normalize_phase(candidate.phase) not in ENVELOPE_VERDICT_PHASES:
        return ""
    target = review_target_for_ticket(ticket)
    if target is None or target.head_sha:
        return ""
    if get_resolver("refuse_mint")(candidate) is not None:
        return ""
    live = cast(
        "LiveHeadRead",
        get_resolver("pr_live_head")(
            slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind, url=target.pr_url
        ),
    )
    if live.unreadable or not is_commit_sha(live.sha):
        msg = (
            f"no review of {target.slug}#{target.pr_id} is queued: no head is recorded for it and the forge did not "
            f"name its current head, so the verdict would bind to no tree. Queue it again once the forge answers."
        )
        raise TaskMintRefusedError(msg)
    return live.sha


def enqueue_phase_task(*, ticket: Ticket, phase: str, reason: str, agent_id: str = "phase-handoff") -> Task:
    """The *phase* task of *ticket* on its canonical phase session: the created row, or the twin that answers."""
    return _mint(ticket, phase=phase, reason=reason, agent_id=agent_id).task


def enqueue_phase_task_once(*, ticket: Ticket, phase: str, reason: str, agent_id: str = "dashboard") -> Task:
    """:func:`enqueue_phase_task` for a caller that needs its own task: refused, naming the twin, unless created."""
    minted = _mint(ticket, phase=phase, reason=reason, agent_id=agent_id, refuse_completed_input=True)
    if minted.outcome == "completed":
        from teatree.core.models.task_input_key import FORCE_RERUN_MARKER

        msg = (
            f"TODO-{minted.task.pk} already completed {phase} from the same input and its result is kept — nothing to "
            f"enqueue. Put {FORCE_RERUN_MARKER}<why>] in the reason to run it again."
        )
        raise DuplicatePhaseTaskError(msg)
    if minted.outcome == "in_flight":
        msg = f"TODO-{minted.task.pk} is already queued for {phase} — nothing to enqueue."
        raise DuplicatePhaseTaskError(msg)
    return minted.task


def enqueue_phase_task_or_skip(
    *, ticket: Ticket, phase: str, reason: str, agent_id: str = "phase-handoff", loop_duty: str = ""
) -> Task | None:
    """For a scan or merge loop, return the new task, or skip a task in flight or an inadmissible phase."""
    try:
        minted = _mint(ticket, phase=phase, reason=reason, agent_id=agent_id, loop_duty=loop_duty)
    except TaskMintRefusedError as refusal:
        warn_throttled(logger, f"enqueue-refused:{ticket.pk}:{normalize_phase(phase)}", "task not queued: %s", refusal)
        return None
    else:
        return minted.task if minted.outcome == "created" else None


def phase_eligible(ticket: Ticket, phase: str) -> bool:
    phase = normalize_phase(phase)
    state = str(ticket.state)
    if ticket.role == Ticket.Role.REVIEWER:
        return phase == "reviewing" and state in transition_source_states("mark_reviewed_externally")
    if phase == "coding":
        return bool(coding_route(ticket))
    transition_name = {"scoping": "scope", "testing": "test", "reviewing": "review", "shipping": "ship"}.get(phase)
    return transition_name is not None and state in transition_source_states(transition_name)
