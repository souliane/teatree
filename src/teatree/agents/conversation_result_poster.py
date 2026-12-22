"""A planning task on a conversation advances no ticket, so its plan reaches the requester only through this post.

The text is built from the returned plan alone, never from the thread or the ticket description.
"""

import logging
import re

from teatree.agents.coordinator_answer_contract import MAX_CHARS
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task, ThreadBinding
from teatree.core.notify import NotifyKind, NotifyOptions, NotifyReason, notify_user_outcome

logger = logging.getLogger(__name__)

BUILD_HINT = "To have this built, reply in this thread and ask."
SUMMARY_LIMIT = MAX_CHARS - len(f"…\n{BUILD_HINT}")


def post_conversation_plan(task: Task, result: AgentResultBlob, *, phase: str) -> bool:
    """Return whether the effect is settled, including plans that have no applicable thread."""
    ticket = task.ticket
    plan_text = result.get("plan_text")
    if (
        normalize_phase(phase or task.phase) != "planning"
        or not ticket.is_conversation()
        or not isinstance(plan_text, str)
        or not plan_text.strip()
    ):
        return True
    binding = ThreadBinding.of_task(task).first()
    if binding is None:
        return True
    try:
        outcome = notify_user_outcome(
            f"{plan_summary(plan_text)}\n{BUILD_HINT}",
            kind=NotifyKind.ANSWER,
            idempotency_key=f"conversation-plan:{task.pk}",
            audience=NotifyAudience.ADMIN_DELIVERY,
            options=NotifyOptions(requested_push=True, ticket_id=ticket.pk, thread_ts=binding.thread_ts),
        )
    except Exception:
        logger.warning("conversation plan post failed for task %s", task.pk, exc_info=True)
        return False
    return outcome.sent or outcome.reason == NotifyReason.REFUSED


def plan_summary(plan_text: str) -> str:
    first, *rest = re.split(r"\n\s*\n", plan_text.strip())
    if first.startswith("#") and rest:
        first = f"{first}\n{rest[0]}"
    summary = re.sub(r"^#+\s*", "", first)
    return summary if len(summary) <= SUMMARY_LIMIT else f"{summary[:SUMMARY_LIMIT].rstrip()}…"
