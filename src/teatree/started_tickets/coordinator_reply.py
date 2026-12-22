"""A free-text reply that picks none of a card's options is an instruction to the coordinator, never ticket work."""

import logging
from collections.abc import Sequence

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.slack_answer.card_discussion import hand_card_order
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.types import AskerLevel

logger = logging.getLogger(__name__)


def _message(question: DeferredQuestion) -> str:
    labels = ", ".join(repr(option.label) for option in CardOption.parse_all(question.options_json))
    return (
        f"The owner replied in the thread of the card that asked: {question.question}\n"
        f"Their reply: {question.answer_text.strip()}\n"
        f"The card offered {labels or 'no options'}. The reply picks none of them, and the owner answered no earlier "
        "card of this ticket with one, so nothing was applied. Read it as a message to you: act on it and answer "
        "the owner in this thread."
    )


def hand_over(question: DeferredQuestion, tickets: Sequence[Ticket], *, dry_run: bool) -> str:
    """Start a coordinating task on the reply, answered in the card's thread, and close the card with no task."""
    if dry_run:
        return f"would hand the reply to question #{question.pk} to the coordinator"
    if DeferredQuestion.objects.filter(pk=question.pk, applied_at__isnull=False).exists():
        return f"the reply to question #{question.pk} was handled already"
    origin = WorkOrigin(
        overlay=tickets[0].overlay if tickets else "",
        channel=question.slack_channel,
        slack_ts=question.slack_ts,
        coalesced_ts=(question.slack_ts,),
        text=_message(question),
        thread_root=question.slack_ts,
        level=AskerLevel.ADMIN,
    )
    task_pk = hand_card_order(question, origin)
    if task_pk is None:
        return f"the reply to question #{question.pk} is being handed over already"
    if not task_pk:
        logger.warning("No coordinator took the reply to question %s yet; the next pass tries again", question.pk)
        return f"the reply to question #{question.pk} picks no option; no coordinator took it yet"
    return f"handed the reply to question #{question.pk} to the coordinator in task {task_pk}; nothing applied"
