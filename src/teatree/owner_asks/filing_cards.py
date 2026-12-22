"""The one card that asks the owner before an old message becomes a request, and their answer applied to the message."""

import datetime as dt
import logging

from django.db import transaction
from django.db.models import Q, QuerySet

from teatree.core.asking.ladder import ask
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.owner_dm.card_send import tell_after_commit
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.ops.models.owner_ask_confirmation import DROP_LABEL
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage

logger = logging.getLogger(__name__)

FILING_MARKER_PREFIX = "factory-owner-message:"
FILE_LABEL = "yes, file it"
_FILED = "Your message is filed as a request."
_CLOSED = "Your message is closed and nothing was filed."
_YES = frozenset({FILE_LABEL, "yes"})
_STALE = Q(dismissed_at__isnull=False, resolved_via=DeferredQuestion.ResolvedVia.STALE)


def _cards_of(message_pk: int) -> QuerySet[DeferredQuestion]:
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{FILING_MARKER_PREFIX}{message_pk}:")


def card_awaiting_settlement(message_pk: int) -> DeferredQuestion | None:
    return _cards_of(message_pk).filter(applied_at__isnull=True).exclude(_STALE).first()


def _card_for(message: OwnerAskMessage) -> tuple[str, QuestionCard]:
    sent = f"{message.captured_at:%d %b %Y}"
    question = f"Should I file your message of {sent} as a request?"
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=(f"I read your message of {sent} again and found no request or issue that already covers it",),
        blocker="Only you can say whether an old message becomes a request.",
        why="Nothing from your older messages is filed without your yes.",
        options=(
            CardOption(FILE_LABEL, "the request is filed as I read it here", recommended=True),
            CardOption(DROP_LABEL, "the message is closed and nothing is filed"),
        ),
        about=CardSubject.factory(f"Your message of {sent}"),
        quoted=" ".join(message.summary.split()),
    )
    return question, card


def ask_before_filing(message: OwnerAskMessage, summary: str) -> DeferredQuestion:
    """Write the summary on *message* and raise its one card; the message stays unfiled until the owner answers."""
    with transaction.atomic():
        message = OwnerAskMessage.objects.select_for_update().get(pk=message.pk)
        if message.disposition != Disposition.UNFILED:
            msg = f"{message} already has a disposition"
            raise OwnerAskError(msg)
        if (waiting := card_awaiting_settlement(message.pk)) is not None:
            msg = f"{message} already waits on question {waiting.pk}: the owner answers it before a second one is asked"
            raise OwnerAskError(msg)
        message.write_summary(summary)
        question, card = _card_for(message)
        marker = f"{FILING_MARKER_PREFIX}{message.pk}:{_cards_of(message.pk).count() + 1}"
        try:
            return ask(question, card=card, marker=marker).row
        except DeferredQuestionError as exc:
            msg = f"the owner's card was refused: {exc}"
            raise OwnerAskError(msg) from exc


def _said_yes(card: DeferredQuestion) -> bool:
    return card.answer_text.strip().casefold().strip(" .!") in _YES


def _answered_by_no_admin(card: DeferredQuestion) -> bool:
    return card.answered_at is not None and not card.answered_by_an_admin


def _settle(card: DeferredQuestion) -> OwnerAskMessage | None:
    message_pk = int(card.dedupe_marker.removeprefix(FILING_MARKER_PREFIX).partition(":")[0])
    message = OwnerAskMessage.objects.unfiled().filter(pk=message_pk).first()
    if message is None:
        return None
    if _answered_by_no_admin(card):
        logger.warning("question %s was not answered by an admin, so message %s stays unfiled", card.pk, message.pk)
        return None
    if card.dismissed_at is None and card.answered_at is not None and _said_yes(card):
        message.file()
    else:
        message.mark_not_an_ask(f"the owner did not confirm filing it (question {card.pk})")
    return message


def apply_answer(card: DeferredQuestion) -> bool:
    """The registered applier of every filing card: an admin's yes files the message, their other answers close it."""
    if (message := _settle(card)) is not None:
        said = _FILED if message.disposition == Disposition.FILED else _CLOSED
        tell_after_commit(card, said, key=f"owner-message-settled:{card.pk}")
    return True


def close_dismissed(now: dt.datetime) -> list[int]:
    """Close the message of each card dismissed unanswered, a dismissal being a no; the ids it closed."""
    dismissed = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=FILING_MARKER_PREFIX, applied_at__isnull=True, dismissed_at__isnull=False
    )
    closed: list[int] = []
    for card in dismissed.exclude(_STALE).order_by("pk"):
        try:
            with transaction.atomic():
                claimed = DeferredQuestion.objects.filter(pk=card.pk, applied_at__isnull=True)
                if claimed.update(applied_at=now) == 1 and (message := _settle(card)) is not None:
                    closed.append(message.pk)
        except Exception:
            logger.exception("the dismissal of question %s was not applied; the next tick retries it", card.pk)
    return closed
