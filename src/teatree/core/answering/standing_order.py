"""An admin's order under a factory card stands for its kind of decision: a later card of that kind is not asked.

The one written rule: a card the factory raises with no task waiting on it, whose raiser names its kind of decision
and its overlay, is settled at record by the newest standing order for that kind in that overlay and handed to that
overlay's coordinator. A credentials card or an action card is never settled this way, and the hand-off names the
steps the order never covers, so those still stop and are said once.
"""

import json
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from teatree.core.answering.escalation import reach_coordinator
from teatree.core.answering.grant_answer import OWNER_QUESTION_GATE
from teatree.core.answering.question_coordinator import settle_under_grant
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.owner_card_recording import CardContext
from teatree.core.models.owner_grant import (
    ORDER_NEVER_COVERS,
    UNSHIPPED_WORK_RULE,
    GrantScope,
    GrantWitness,
    OwnerGrant,
)
from teatree.core.models.owner_grant_use import OwnerGrantUse

STANDING_ORDER_ACTION = "standing_order"
#: The one card kind an admin's reply becomes a standing order for.
PARKED_MARKER_PREFIX = "parked-tickets:"
_KIND_PREFIX = "decision:"
DANGER_STOPS = (
    f"The order never covers {ORDER_NEVER_COVERS}: stop only the step that needs one of them and say so once in plain "
    f"words. Rule 1 applies: {UNSHIPPED_WORK_RULE}."
)


def kind_subject(row: DeferredQuestion, card: QuestionCard) -> str:
    """The grant subject naming *card*'s overlay and kind of decision, or empty when no standing order may decide it."""
    if not row.dedupe_marker.startswith(PARKED_MARKER_PREFIX):
        return ""
    if row.parked_task_id or row.task_session_id or card.action is not None or not card.repeat_key:
        return ""
    if card.decision is AdminDecision.CREDENTIALS or not (overlay := CardContext.overlay(row)):
        return ""
    return f"{_KIND_PREFIX}{overlay}:{card.repeat_key}"


def standing_order(row: DeferredQuestion, card: QuestionCard) -> OwnerGrant | None:
    """The one answer to "has an admin already ordered what to do with this kind of card?"."""
    subject = kind_subject(row, card)
    return OwnerGrant.objects.naming(OWNER_QUESTION_GATE, subject) if subject else None


def record_standing_order(
    row: DeferredQuestion, *, quote: str, source: str, recorded_by: str, said_at: datetime | None = None
) -> OwnerGrant | None:
    """Keep an admin's order under *row* as the standing order for its kind; ``None`` for a card it cannot cover."""
    card = QuestionCard.from_row(row.evidence, row.options_json)
    subject = kind_subject(row, card) if card is not None else ""
    if not subject or not quote.strip():
        return None
    return OwnerGrant.objects.record(
        quote=quote,
        source=source,
        recorded_by=recorded_by,
        scope=GrantScope(gates=(OWNER_QUESTION_GATE,), subject=subject),
        witness=GrantWitness(said_at=said_at, quote_found=True),
    )


def case_lines(row: DeferredQuestion) -> str:
    """What a coordinator carrying out an order needs besides the order: the case data and the stops."""
    context = CardContext.case_data(row)
    data = f"Case data: {json.dumps(context, sort_keys=True)}\n" if context else ""
    return f"{data}{DANGER_STOPS}"


def _brief(row: DeferredQuestion, grant: OwnerGrant) -> str:
    checked = row.evidence.get("checked", []) if isinstance(row.evidence, dict) else []
    return (
        f"The factory raised card {row.pk}, which asks: {row.question}\n"
        f"Checked: {' '.join(str(fact) for fact in checked)}\n"
        f"An admin already ordered what to do with this kind of card, so nobody is asked: {grant.quote}\n"
        f"Carry that order out for this case as that admin, through the normal lifecycle. {case_lines(row)}"
    )


def carry_out_standing_order(row: DeferredQuestion, card: QuestionCard) -> bool:
    """Settle *row* under its kind's standing order and hand it to the coordinator; ``False`` leaves it to be asked."""
    grant = standing_order(row, card)
    if grant is None:
        return False
    with transaction.atomic():
        resolved = settle_under_grant(
            row,
            grant.quote,
            action=STANDING_ORDER_ACTION,
            note=grant.citation(),
            resolver_id=f"grant:{grant.pk}",
        )
        if resolved is None:
            return False
        try:
            task = reach_coordinator(
                CardContext.overlay(resolved),
                ticket_id=None,
                event_id=f"standing-order:{resolved.pk}",
                message=_brief(resolved, grant),
            )
        except TaskMintRefusedError:
            task = None
        if task is None:
            transaction.set_rollback(True)
            return False
        resolved.evidence[ORDER_KEY] = task.pk
        resolved.applied_at = timezone.now()
        resolved.save(update_fields=["evidence", "applied_at"])
        OwnerGrantUse.objects.create(
            grant=grant,
            gate=OWNER_QUESTION_GATE,
            actor=STANDING_ORDER_ACTION,
            subject=kind_subject(row, card),
            verified=grant.quote_found,
        )
    row.refresh_from_db()
    return True
