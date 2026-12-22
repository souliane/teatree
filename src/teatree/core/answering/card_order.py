"""An admin's words that pick none of a card's options settle it as their order, handed once to who carries it."""

import json
from collections.abc import Callable
from typing import cast

from django.db import transaction
from django.utils import timezone

from teatree.agents.data_fence import data_rule, fenced
from teatree.config.resolution import resolved_overlay_name
from teatree.core.answering.escalation import reach_coordinator
from teatree.core.modelkit.advisory_lock import advisory_session_claim
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.gate_registry import CARD_CONVERSATION, get_resolver
from teatree.core.models import Task
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.owner_card_recording import CardContext
from teatree.core.models.question_actions import is_action_question

type Carrier = Callable[[DeferredQuestion], Task | None]

_WORDS_LABEL = "ADMIN ANSWER"
_ORDER_CLAIM = "order_dispatch"


def settle_as_order(question: DeferredQuestion, carrier: Carrier) -> int | None:
    """The task that took the admin's words, 0 when none took them yet, None while another hand-over holds the card.

    The answered card stays retryable until its idempotent carrier has a recorded task.
    """
    event = f"owner-card:{question.pk}"
    with advisory_session_claim(event) as claimed:
        if not claimed:
            return None
        with transaction.atomic():
            current = DeferredQuestion.objects.select_for_update().get(pk=question.pk)
            if current.applied_at is not None:
                return int(current.evidence.get(ORDER_KEY) or 0)
            if current.evidence.get(_ORDER_CLAIM) != event:
                current.evidence[_ORDER_CLAIM] = event
                current.save(update_fields=["evidence"])
        task = carrier(current)
        if task is None:
            return 0
        with transaction.atomic():
            current = DeferredQuestion.objects.select_for_update().get(pk=question.pk)
            if not Task.objects.filter(pk=task.pk).exists():
                return 0
            current.evidence.pop(_ORDER_CLAIM, None)
            current.evidence[ORDER_KEY] = task.pk
            current.applied_at = timezone.now()
            current.save(update_fields=["evidence", "applied_at"])
            return task.pk


def coordinator_carrier(*, overlay: str, ticket_id: int | None, key: str, summary: str, brief: str) -> Carrier:
    """The live coordinator in the card's thread, else the standing coordinator of *overlay* resumed with the words."""

    def carry(row: DeferredQuestion) -> Task | None:
        open_conversation = cast("Callable[..., Task | None]", get_resolver(CARD_CONVERSATION))
        try:
            task = open_conversation(row, overlay=overlay, key=key, summary=summary, brief=brief)
        except StartNotApprovedError:
            task = None
        return task or reach_coordinator(
            overlay,
            ticket_id=ticket_id,
            event_id=f"{key}:{row.pk}",
            message=f"{fenced(_WORDS_LABEL, row.answer_text)}\n{data_rule(_WORDS_LABEL)}\n{brief}",
        )

    return carry


def hand_decision_to_coordinator(row: DeferredQuestion) -> bool:
    """Hand the card and its admin's decision to the coordinator taking the work."""
    if row.audience != row.Audience.ADMIN_QUESTION or not row.answered_by_an_admin or row.dismissed_at:
        return False
    if row.parked_task_id or row.task_session_id or is_action_question(row):
        return False
    case = {
        "question": row.question,
        "marker": row.dedupe_marker,
        "evidence": row.evidence,
        "options": json.loads(row.options_json or "[]"),
    }
    brief = (
        "Carry out the admin's answer for this case through the normal workflow.\n"
        f"{fenced('CARD', json.dumps(case, ensure_ascii=False))}\n{data_rule('CARD')}"
    )
    carry = coordinator_carrier(
        overlay=CardContext.overlay(row) or resolved_overlay_name(None),
        ticket_id=None,
        key="card-answer",
        summary=f"Apply the decision on question #{row.pk}",
        brief=brief,
    )
    return bool(settle_as_order(row, carry))
