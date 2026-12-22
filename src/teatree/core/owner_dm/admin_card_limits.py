"""The daily reminder naming each admin card that waits in the admin card channel."""

import logging
from typing import TYPE_CHECKING

from django.db.models import QuerySet
from django.utils import timezone

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.reask_cadence import REMINDER_HEAD, REMINDER_KEY_PREFIX, first_posted_at
from teatree.core.models import DeferredQuestion
from teatree.core.models.owner_card_recording import CardContext
from teatree.core.models.owner_card_subject import TicketReferences
from teatree.core.models.question_subject import subject_ticket
from teatree.core.notify import NotifyKind, notify_user_outcome, resolve_owner_dm_backend
from teatree.core.notify_ledger import claim_delivery_slot, finalize_failed, release_unsent_claim
from teatree.core.notify_payload import owner_question_payload
from teatree.core.notify_targets import resolve_user_id
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_dm.admin_post_contract import reminder_bullet_problems
from teatree.core.owner_question_message import age_phrase
from teatree.types import question_card_kind

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)


def _open_posted(channel: str) -> QuerySet[DeferredQuestion]:
    return DeferredQuestion.owner_pending().exclude(slack_ts="").filter(slack_channel=channel)


def _card_link(row: DeferredQuestion, backend: "MessagingBackend | None") -> str:
    card = QuestionCard.from_row(row.evidence, row.options_json)
    kind = question_card_kind(row)
    ticket = subject_ticket(row)
    overlay = ticket.overlay if ticket is not None else CardContext.overlay(row)
    subject = (
        TicketReferences.with_titles(card.about.title, overlay=overlay)
        if card is not None and card.about is not None
        else None
    )
    named = subject or (f"a {kind.words} card" if kind is not None else "a card")
    permalink = backend.get_permalink(channel=row.slack_channel, ts=row.slack_ts) if backend is not None else ""
    return f"<{permalink}|{named}>" if permalink else named


def _card_line(row: DeferredQuestion, backend: "MessagingBackend | None", *, key: str) -> str | None:
    """*row*'s line in the reminder; ``None`` when the admin rules refuse it, told once a day under its own key."""
    shown = _card_link(row, backend)
    line = f"- {shown}, asked {age_phrase(timezone.now() - first_posted_at(row.slack_ts, row.created_at))}."
    if not (found := reminder_bullet_problems(line)):
        return line
    card_key = f"{key}:question-{row.pk}"
    claim = claim_delivery_slot(card_key, kind=NotifyKind.INFO.value, text="")
    if isinstance(claim, int):
        refusal = "; ".join(dict.fromkeys(problem.rule for problem in found))
        finalize_failed(claim_id=claim, error=refusal, refused=True)
        logger.error("the admin card reminder leaves out question %s: %s", row.pk, refusal)
    return None


def remind_once_a_day(backend: "MessagingBackend | None", *, channel: str) -> None:
    """One reminder a day in *channel*, the admin card channel, naming each card that waits there with its link."""
    if not channel:
        return
    waiting = [row for row in _open_posted(channel).order_by("pk") if question_card_kind(row) is not None]
    if not waiting:
        return
    target = backend or resolve_owner_dm_backend()[0]
    key = f"{REMINDER_KEY_PREFIX}{timezone.now():%Y-%m-%d}"
    lines = [line for row in waiting if (line := _card_line(row, target, key=key))]
    if not lines:
        return
    release_unsent_claim(key)
    reminder, _ = owner_question_payload("\n".join([REMINDER_HEAD, *lines]), None, resolve_user_id())
    try:
        outcome = notify_user_outcome(
            reminder,
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(backend=backend, factory_wide=True, linkify=False),
        )
    except Exception:
        release_unsent_claim(key, including_in_flight=True)
        raise
    if not outcome.sent:
        release_unsent_claim(key)
