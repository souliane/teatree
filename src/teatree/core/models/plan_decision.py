"""Whether a ticket carries a recorded plan decision — the one answer every plan check reads.

Two signals satisfy it, and only these two: any ``PlanArtifact`` row, or a well-formed
trivial-skip marker (a malformed one is absent, never a silent skip). The ``plan()`` FSM
condition, the dispatch refusal, the fresh-mint refusal and the unplanned-redispatch sweep
all read :func:`has_plan_decision`, so none of them can disagree about what "planned" means.
The dispatch and mint refusals read :func:`plan_missing_refusal`, which also lets an own
merge request's fix round, and a task continuing one, through unplanned.

What is closed is the UNRECORDED skip, not the fast path: one ``ticket skip-planning``
records the decision and every refusal below clears.

The sibling refusal for a bookkeeping row (a conversation's ticket, or a loop's schedule row) sits here
too, so the modules that mint tasks read both mint refusals from one place.
"""

from typing import TYPE_CHECKING, cast

from teatree.core.forge_url import MESSAGE_ROW_KIND, is_cadence_anchor_url, umbrella_row
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import (
    CANONICAL_PHASES,
    IMPLEMENTING_PHASES,
    SUBAGENT_BY_IMPLEMENTING_PHASE,
    is_coordinating,
    normalize_phase,
)
from teatree.core.models.errors import NoPlanArtifactError, TaskMintRefusedError
from teatree.core.models.plan_adequacy import is_adequate
from teatree.core.models.row_plan_store import row_plan_gap, row_plan_verdict
from teatree.core.models.trivial_plan_skip import is_trivial_plan_skip

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

#: Greppable marker leading every refusal, matching the ``budget_exceeded:`` sibling.
PLAN_MISSING_PREFIX = "plan_missing: "
#: Leads the reason of the round ``own_mr_fix_rounds.start_fix_round`` mints, and only that round's.
OWN_MR_FIX_ROUND_MARKER = "[own-mr-fix-round]"


def has_plan_decision(ticket: "Ticket") -> bool:
    from teatree.core.models.plan_artifact import PlanArtifact

    if (verdict := row_plan_verdict(ticket)) is not None:
        return verdict
    return PlanArtifact.objects.filter(ticket=ticket).exists() or is_trivial_plan_skip(ticket)


def has_adequate_plan(ticket: "Ticket") -> bool:
    """A plan decision is recorded and its latest plan is adequate; reads the database only, so a guard may call it."""
    from teatree.core.models.plan_artifact import PlanArtifact

    if (verdict := row_plan_verdict(ticket)) is not None:
        return verdict
    if is_trivial_plan_skip(ticket):
        return True
    latest = PlanArtifact.objects.filter(ticket=ticket).order_by("-recorded_at", "-pk").first()
    return latest is not None and is_adequate(latest.adequacy)


def plan_missing_refusal(ticket: "Ticket", *, phase: str, task: "Task | None" = None) -> str | None:
    """The refusal for an implementing *phase* on a ticket with no plan decision, else ``None``.

    *task* is the task minted, dispatched or continued: an author ticket's own merge request fix round needs no plan,
    nor does the debugging task continuing it.
    """
    canonical = normalize_phase(phase)
    if canonical not in IMPLEMENTING_PHASES or has_plan_decision(ticket):
        return None
    if canonical == "debugging" and ticket.role == ticket.Role.AUTHOR and _is_own_mr_fix_round(task):
        return None
    refusal = (
        f"{PLAN_MISSING_PREFIX}refusing to dispatch {SUBAGENT_BY_IMPLEMENTING_PHASE[canonical]} for ticket "
        f"{ticket.pk} ({canonical}) — "
    )
    if (gap := row_plan_gap(ticket)) is not None:
        return f"{refusal}{gap}"
    return (
        f"{refusal}it has no PlanArtifact and no recorded skip-planning, so no decision "
        f"about scope was recorded before code would be written. A ticket description, acceptance criteria, review "
        f"findings and a red CI log are NOT a plan. Record the plan with "
        f'`t3 <overlay> ticket plan {ticket.pk} "<text>"` — one or two sentences is a plan for a one-line fix — or, '
        f"for a trivial mechanical edit, record the skip with `t3 <overlay> ticket skip-planning {ticket.pk} "
        f'--reason "<why>"`.'
    )


def opens_an_own_mr_fix_round(reason: str) -> bool:
    # A prefix, never a substring: other debugging briefs quote fenced text nobody vetted.
    return reason.startswith(OWN_MR_FIX_ROUND_MARKER)


def _is_own_mr_fix_round(task: "Task | None") -> bool:
    while task is not None and normalize_phase(task.phase) == "debugging":
        if opens_an_own_mr_fix_round(task.execution_reason):
            return True
        task = task.parent_task
    return False


def refuse_unplanned_mint(ticket: "Ticket", *, phase: str, task: "Task | None" = None) -> None:
    refusal = plan_missing_refusal(ticket, phase=phase, task=task)
    if refusal is not None:
        raise NoPlanArtifactError(refusal)


CONVERSATION_REFUSED_PREFIX = "conversation_ticket: "
CADENCE_ANCHOR_REFUSED_PREFIX = "cadence_anchor: "
MESSAGE_ROW_REFUSED_PREFIX = "owner_message_row: "

_BUILD_PHASES = IMPLEMENTING_PHASES | {"shipping"}
_LIFECYCLE_PHASES = CANONICAL_PHASES | IMPLEMENTING_PHASES


def non_work_item_refusal(ticket: "Ticket", *, phase: str) -> str | None:
    """The refusal for a phase a bookkeeping row never takes: lifecycle on a loop's row, build on a conversation."""
    canonical = normalize_phase(phase)
    if is_cadence_anchor_url(ticket.issue_url) and canonical in _LIFECYCLE_PHASES:
        return (
            f"{CADENCE_ANCHOR_REFUSED_PREFIX}refusing a {canonical} task on ticket {ticket.pk} — it is a loop's "
            f"schedule row, not a work item, so it stays not_started and takes only its loop's own phase."
        )
    if canonical not in _BUILD_PHASES:
        return None
    if ticket.is_conversation():
        return (
            f"{CONVERSATION_REFUSED_PREFIX}refusing a {canonical} task on ticket {ticket.pk} — it is a "
            f"conversation, not a tracked work item, so nothing built on it could be found or shipped. File the "
            f"request as a work item first; the promotion moves the thread to that ticket, which takes the task."
        )
    if umbrella_row(ticket.issue_url)[0] == MESSAGE_ROW_KIND:
        return (
            f"{MESSAGE_ROW_REFUSED_PREFIX}refusing a {canonical} task on ticket {ticket.pk} — it is an owner "
            f"message nobody has filed, not a tracked work item, so nothing built on it could be found or shipped. "
            f"File it as a work item first; that ticket takes the task."
        )
    return None


def refuse_non_work_item_mint(ticket: "Ticket", *, phase: str) -> None:
    refusal = non_work_item_refusal(ticket, phase=phase)
    if refusal is not None:
        raise TaskMintRefusedError(refusal)


def refuse_coordinating_mint(phase: str) -> None:
    """A coordinating task starts only from the owner's own Slack message, never from another task's phase."""
    if is_coordinating(phase):
        msg = f"refusing a {normalize_phase(phase)} task: it starts only from the owner's own Slack message."
        raise TaskMintRefusedError(msg)


def irrelevance_of(task: "Task") -> str | None:
    """Why the relevance rule would retire *task*, saved or about to be created; ``None`` when it is needed."""
    return cast("str | None", get_resolver("irrelevance_reason")(task))
