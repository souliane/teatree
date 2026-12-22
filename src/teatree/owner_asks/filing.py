"""Bind card answers, start automatic filers and support explicit filing."""

import datetime as dt
import logging
from dataclasses import dataclass
from typing import TypedDict

from django.db import transaction
from django.utils import timezone

from teatree.core.models import Task
from teatree.core.models.approval_dial import switched_on_at
from teatree.core.models.approval_policy import OWNER_MESSAGE_FILING
from teatree.core.models.newest_task import newest_of
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.loop.answered_card import answered_card
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.ops.models.owner_ask_confirmation import owner_said_yes_to
from teatree.ops.models.owner_ask_dispatch import filing_workers_of, start_filing_worker, worker_halted_for_good
from teatree.ops.models.owner_ask_message import INSTALL_MIGRATION, Disposition, OwnerAskMessage, installed_at
from teatree.owner_asks import filing_cards
from teatree.owner_asks.owner_ask_pointer import ASKS_COMMAND, FILE_AS_A_REQUEST, FILE_AS_NO_ASK, file_command
from teatree.owner_asks.owner_ask_settings import stall_after_minutes

logger = logging.getLogger(__name__)
FILING_STARTS_MIGRATION = INSTALL_MIGRATION


@dataclass(frozen=True, slots=True)
class FilingReport:
    bound: list[int]
    decided: list[int]
    started: list[int]
    failed: list[str]


class FileReceipt(TypedDict):
    ask_id: int | None
    question_id: int | None


def message_for_filing(message_id: int, requester: Operator | None = None) -> OwnerAskMessage:
    messages = OwnerAskMessage.objects.select_related("asker")
    if requester is not None:
        messages = messages.filter(asker=requester)
    message = messages.filter(pk=message_id).first()
    if message is None:
        reason = f"no message:{message_id}"
        raise OwnerAskError(reason)
    return message


def file_request(message: OwnerAskMessage, summary: str) -> FileReceipt:
    if is_backlog(message):
        question = filing_cards.ask_before_filing(message, summary)
        return {"ask_id": None, "question_id": question.pk}
    return {"ask_id": message.file(summary=summary).pk, "question_id": None}


def bind_card_answers() -> list[int]:
    """File each message the loop applied as a card's answer under that card; the ids it bound."""
    bound: list[int] = []
    answers = OwnerAskMessage.objects.unfiled().filter(
        pending_chat_injection__answer_kind=PendingChatInjection.AnswerKind.QUESTION_REPLY
    )
    for message in answers.select_related("pending_chat_injection"):
        injection = message.pending_chat_injection
        if injection is None or (question := answered_card(injection)) is None:
            continue
        message.mark_card_answer(question)
        bound.append(message.pk)
    return bound


def filing_brief(message: OwnerAskMessage) -> str:
    brief = (
        f"Owner message {message.pk} has no disposition yet. The words are not stored: read it at "
        f"{message.read_pointer}, then give it exactly one with `{file_command(message.pk)}`. "
        "A request needs a summary in your own words, at most 240 characters; never a copy of the owner's words. "
        f"{ASKS_COMMAND} show lists the asks it may belong to."
    )
    if not is_backlog(message):
        return brief
    return (
        f"{brief} The owner sent it on {message.captured_at:%Y-%m-%d}, before messages were filed: investigate it. "
        "When it no longer matters or an ask or issue already covers it, give it "
        f"`{file_command(message.pk, FILE_AS_NO_ASK)}` naming what covers it or why it no longer matters. "
        f"When it still matters and is new, run `{file_command(message.pk, FILE_AS_A_REQUEST)}`: that files nothing "
        "yet, it puts one card to the owner with your summary, and the request is filed only on a yes."
    )


def is_backlog(message: OwnerAskMessage) -> bool:
    """A message captured before the filer started: its request is filed only once the owner has said yes."""
    since = filing_started_at()
    return since is not None and message.captured_at < since


def _is_being_filed(message: OwnerAskMessage, now: dt.datetime) -> bool:
    if filing_cards.card_awaiting_settlement(message.pk) is not None:
        return True
    recent = now - dt.timedelta(minutes=stall_after_minutes())
    tasks = filing_workers_of(message.pk)
    if tasks.filter(status__in=Task.Status.active()).exists() or tasks.filter(created_at__gte=recent).exists():
        return True
    return worker_halted_for_good(newest_of(tasks))


def filing_started_at() -> dt.datetime | None:
    """When the app was installed, or an admin's later switch back on; a message captured before then is a backlog."""
    shipped = installed_at()
    if shipped is None:
        return None
    switched_on = switched_on_at(OWNER_MESSAGE_FILING)
    return switched_on if switched_on is not None and switched_on > shipped else shipped


def filing_off_reason() -> str:
    """Why no filer can start on this box now, or ``""``; the one rule the tick, the worker start and the check read."""
    if not owner_said_yes_to(OWNER_MESSAGE_FILING):
        return f"filing is switched off on the approval dial ({OWNER_MESSAGE_FILING} is not auto)"
    if filing_started_at() is None:
        return f"the filer's start migration {FILING_STARTS_MIGRATION} has not run on this box"
    return ""


def start_filers(cap: int, now: dt.datetime | None = None) -> tuple[list[int], list[str]]:
    """Start at most *cap* filers for messages still awaiting a disposition."""
    clock = now or timezone.now()
    started: list[int] = []
    failed: list[str] = []
    if filing_off_reason():
        return started, failed
    candidates = OwnerAskMessage.objects.eligible_for_automatic_filing().filter(disposition=Disposition.UNFILED)
    for message in candidates.order_by("pk").iterator():
        if len(started) >= cap:
            break
        try:
            with transaction.atomic():
                current = candidates.select_for_update().filter(pk=message.pk).first()
                if current is None or _is_being_filed(current, clock):
                    continue
                if start_filing_worker(current.pk, filing_brief(current)) is None:
                    break
        except Exception as exc:
            logger.exception("message:%s: no worker could be started to file it", message.pk)
            failed.append(f"message:{message.pk} no worker could be started to file it: {exc}")
            continue
        started.append(message.pk)
    return started, failed


def file_messages(cap: int, now: dt.datetime) -> FilingReport:
    """The one filing entry: bind card answers, close messages whose card was dismissed, start at most *cap* filers."""
    bound = bind_card_answers()
    decided = filing_cards.close_dismissed(now)
    started, failed = start_filers(cap, now)
    return FilingReport(bound, decided, started, failed)
