"""The input key of a phase task, and whether a finished task's result outlives its run."""

import hashlib
import json
from typing import TYPE_CHECKING

from teatree.core.modelkit.git_observations import lenient_checkout_reads
from teatree.core.modelkit.phases import CHECKOUT_PHASES, normalize_phase
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.newest_task import newest_of
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.self_review import SelfReview
from teatree.core.models.ticket_checkouts import checkout_heads, checkout_paths
from teatree.utils import git
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

_PLANNING = "planning"
_REVIEWING = "reviewing"
KEYED_PHASES = frozenset({_PLANNING, _REVIEWING}) | CHECKOUT_PHASES
# An operator reason that carries this runs a phase again although a finished twin answers for it.
FORCE_RERUN_MARKER = "[force-rerun: "


def _findings(ticket: "Ticket") -> list[int]:
    hold = SelfReview.open_hold_for(ticket)
    merge_verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge")
    return [
        hold.task_pk if hold is not None else 0,
        merge_verdict.pk if merge_verdict is not None and merge_verdict.failed_items() else 0,
    ]


def input_key(ticket: "Ticket", *, phase: str, reason: str) -> str:
    """The digest of what a *phase* task on *ticket* would work from; ``""`` when the phase or the heads give none."""
    canonical = normalize_phase(phase)
    with lenient_checkout_reads():
        heads = checkout_heads(ticket)
    # A plan is the planning phase's own output, and an unread checkout proves nothing about what is on it.
    if canonical not in KEYED_PHASES or (canonical != _PLANNING and not heads):
        return ""
    plan = PlanArtifact.objects.filter(ticket=ticket).order_by("-recorded_at", "-pk").values_list("pk", flat=True)
    inputs = [
        ticket.pk,
        canonical,
        heads,
        0 if canonical == _PLANNING else plan.first() or 0,
        _findings(ticket),
        reason,
    ]
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _all_pushed(ticket: "Ticket") -> bool:
    paths = checkout_paths(ticket)
    try:
        return bool(paths) and not any(git.commits_absent_from_all_remotes(path, "HEAD") for path in paths)
    except (CommandFailedError, OSError, ValueError):
        return False


def result_is_durable(task: "Task") -> bool:
    """Whether the COMPLETED *task* left its result somewhere a rerun would only repeat."""
    canonical = normalize_phase(task.phase)
    if canonical == _PLANNING:
        return has_plan_decision(task.ticket)
    if canonical == _REVIEWING:
        return SelfReview.of_task(task) is not None
    return canonical in CHECKOUT_PHASES and _all_pushed(task.ticket)


def finished_same_input(ticket: "Ticket", *, key: str, reason: str) -> "Task | None":
    """The COMPLETED task minted from the input a new *phase* task would have, when its result is kept.

    Only an operator's verb may stop on it: a finished task starts nothing, so an automated caller
    that took it for its task would leave the ticket waiting.
    """
    if not key or FORCE_RERUN_MARKER in reason:
        return None
    finished = newest_of(ticket.tasks.filter(input_key=key, status="completed"))
    return finished if finished is not None and result_is_durable(finished) else None
