"""A held owner card's way out: to a coordinator for each hold, and, when a fact was left unchecked, to the owner.

The card composer holds a card whose facts leave unchecked something a tool could read, or whose option hands the
owner a manual step (:func:`~teatree.core.modelkit.card_composition.investigation_hold`). Each hold is handed to the
coordinator once. A card held on a fact left unchecked reaches the owner in its recorded wording, through every send
check, once ``ESCALATION_DEADLINE`` passes after the hold; a recorded wording the checks refuse keeps it held and
counts no failed wording. A card that hands the owner a step is never sent: the coordinator takes the step, and the
card is retired once its cause is gone, by the heal checks of :mod:`teatree.core.question_heal`.
"""

import datetime as dt
import logging
from dataclasses import replace

from django.utils import timezone

from teatree.agents.data_fence import data_rule, fenced
from teatree.core.answering.escalation import DEADLINE_MINUTES, ESCALATION_DEADLINE, reach_coordinator
from teatree.core.modelkit.card_composition import (
    FAILED_AT_KEY,
    HANDED_KEY,
    MANUAL_STEP,
    RELEASED_KEY,
    UNCHECKED,
    held_q,
    investigation_hold,
)
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.owner_card_recording import CardContext
from teatree.core.owner_dm.question_ticket import single_question_ticket_id
from teatree.loop.owner_card_composer import (
    COMPOSE_PER_PASS,
    MAX_REASON_CHARS,
    Composed,
    Failed,
    recorded_wording,
    settle,
    stored_evidence,
)

logger = logging.getLogger(__name__)


def held_for_check() -> list[DeferredQuestion]:
    """Pending owner cards a verdict holds for the factory to check first, oldest first, sent ones included."""
    return list(DeferredQuestion.owner_pending().filter(held_q()).order_by("pk"))


def _check_brief(row: DeferredQuestion, verdict: str) -> str:
    label = "COMPOSER VERDICT"
    found = f"{fenced(label, verdict)}\n{data_rule(label)}\n"
    if verdict.startswith(MANUAL_STEP):
        return (
            f"Owner card {row.pk} is held: one of its options hands the owner a step the factory can take.\n{found}"
            "Do that step yourself and give the task waiting on the card what it needs. The card is never sent to "
            "the owner; the factory retires it once its cause is gone."
        )
    return (
        f"Owner card {row.pk} is held: it asks the owner before checking something the tools can read.\n{found}"
        "Check it yourself and give the task waiting on the card what you found. Unless its cause is gone first, "
        f"the card reaches the owner as recorded {DEADLINE_MINUTES} minutes after it was held."
    )


def _hold(row: DeferredQuestion) -> str:
    return str(row.evidence.get(FAILED_AT_KEY, ""))


def _hand_to_coordinator(row: DeferredQuestion) -> None:
    """Hand this hold of *row* to a coordinator; the record says when, which task, and whether none could start."""
    hold = _hold(row)
    handed = row.evidence.get(HANDED_KEY)
    handed = handed if isinstance(handed, dict) and handed.get("hold") == hold else {}
    if handed.get("task") is not None:
        return
    ticket_id = single_question_ticket_id(row)
    overlay = Ticket.objects.filter(pk=ticket_id).values_list("overlay", flat=True).first() if ticket_id else None
    refused = ""
    try:
        task = reach_coordinator(
            overlay or CardContext.overlay(row),
            ticket_id=ticket_id,
            event_id=f"card-check:{row.pk}:{hold}",
            message=_check_brief(row, investigation_hold(row.evidence)),
        )
    except TaskMintRefusedError as exc:
        task, refused = None, str(exc)[:MAX_REASON_CHARS]
    if refused and not handed.get("refused"):
        logger.warning("owner card %s: no coordinator task could be started to check it: %s", row.pk, refused)
    record = {"hold": hold, "at": timezone.now().isoformat(), "task": task.pk if task is not None else None}
    evidence = {**stored_evidence(row), HANDED_KEY: {**record, **({"refused": refused} if refused else {})}}
    if DeferredQuestion.objects.filter(pk=row.pk, evidence=row.evidence).update(evidence=evidence):
        row.evidence = evidence


def _due_for_owner(row: DeferredQuestion) -> bool:
    """A card held on a fact left unchecked reaches the owner past the deadline; one handing over a step never."""
    if not investigation_hold(row.evidence).startswith(UNCHECKED):
        return False
    try:
        held_at = dt.datetime.fromisoformat(_hold(row))
    except ValueError:
        return True
    return timezone.now() - held_at >= ESCALATION_DEADLINE


def _release(row: DeferredQuestion) -> None:
    """Send *row* to the owner as recorded; a recorded wording the checks refuse stays held, never a failed wording."""
    if row.composed_at is not None:
        DeferredQuestion.objects.filter(pk=row.pk, evidence=row.evidence).update(
            evidence={**row.evidence, RELEASED_KEY: True}
        )
        return
    if isinstance(outcome := recorded_wording(row), Composed):
        settle(row, replace(outcome, released=True))


def held_card_state(row: DeferredQuestion) -> str:
    """Who has this hold of *row* and what becomes of it, in the words the doctor prints."""
    handed = row.evidence.get(HANDED_KEY)
    handed = handed if isinstance(handed, dict) and handed.get("hold") == _hold(row) else {}
    if handed.get("task") is not None:
        taken = f"the coordinator was handed it at {handed.get('at')} (task {handed.get('task')})"
    elif handed.get("refused"):
        taken = f"no coordinator task could be started ({handed.get('refused')})"
    else:
        taken = "no coordinator has taken it yet"
    if investigation_hold(row.evidence).startswith(MANUAL_STEP):
        return f"{taken}; it is never sent and is retired once its cause is gone"
    if isinstance(outcome := recorded_wording(row), Failed):
        return f"{taken}; its recorded wording cannot be sent ({outcome.reason})"
    return f"{taken}; it reaches the owner as recorded {DEADLINE_MINUTES} minutes after it was held"


def route_held_cards(limit: int = COMPOSE_PER_PASS) -> None:
    """Hand each held card's current hold to a coordinator, and send at most *limit* that are due to the owner."""
    released = 0
    for row in held_for_check():
        _hand_to_coordinator(row)
        if released < limit and _due_for_owner(row):
            released += 1
            _release(row)


__all__ = ["held_card_state", "held_for_check", "route_held_cards"]
