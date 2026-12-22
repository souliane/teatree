"""The refusals a dispatch answers before its harness opens."""

from typing import TYPE_CHECKING

from teatree.agents.credential_owner import user_credential_refusal
from teatree.core.gates.closed_issue_dispatch_gate import closed_issue_dispatch_refusal
from teatree.core.gates.review_recordability_gate import unrecordable_review_refusal
from teatree.core.models.plan_decision import non_work_item_refusal, plan_missing_refusal
from teatree.core.publishing.owner_voice import owner_voice_refusal

if TYPE_CHECKING:
    from teatree.core.models import Task


def pre_harness_refusal(task: "Task", *, phase: str) -> str | None:
    """Why this dispatch must not run at all, or ``None`` to proceed.

    Every check is resolved BEFORE the harness: for a
    resumed pydantic_ai task, resolving the harness destructively pops the parked
    ancestor's thread, and a refused dispatch must never trigger that pop or the
    conversation is lost even though the run never starts.

    Order is cheapest-first: the plan and unrecordable-review checks read the
    local DB, while the closed-issue check costs a forge round trip, so it runs only once
    the free refusals have passed.
    """
    bookkeeping_refusal = non_work_item_refusal(task.ticket, phase=phase)
    if bookkeeping_refusal is not None:
        return bookkeeping_refusal
    credential_refusal = user_credential_refusal(task)
    if credential_refusal is not None:
        return credential_refusal
    plan_refusal = plan_missing_refusal(task.ticket, phase=phase, task=task)
    if plan_refusal is not None:
        return plan_refusal
    voice_refusal = owner_voice_refusal(task)
    if voice_refusal is not None:
        return voice_refusal
    unrecordable = unrecordable_review_refusal(task, phase=phase)
    if unrecordable is not None:
        return unrecordable
    return closed_issue_dispatch_refusal(task.ticket, phase=phase)
