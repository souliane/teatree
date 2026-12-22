"""The one send an owner card and its thread replies go through; light enough for the cold tick."""

from functools import partial
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions, NotifyOutcome

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.core.models import DeferredQuestion


def send_owner_question(text: str, key: str, options: NotifyOptions) -> NotifyOutcome:
    return notify_user_outcome(
        text, kind=NotifyKind.QUESTION, idempotency_key=key, audience=NotifyAudience.ADMIN_QUESTION, options=options
    )


def reply_in_card_thread(
    row: "DeferredQuestion",
    text: str,
    *,
    key: str,
    backend: "MessagingBackend | None" = None,
    user_id: str | None = None,
) -> NotifyOutcome:
    """One short plain reply in *row*'s posted thread, through the card's own send path; *key* keeps it to once."""
    thread = row.thread_ts or row.slack_ts
    options = NotifyOptions(backend=backend, user_id=user_id, question_id=row.pk, thread_ts=thread, linkify=False)
    return send_owner_question(text, key, options)


def tell_after_commit(row: "DeferredQuestion", text: str, *, key: str) -> None:
    """Reply *text* in *row*'s posted thread once the answer it reports is committed; a failed send is logged."""
    if text and row.slack_ts:
        transaction.on_commit(partial(reply_in_card_thread, row, text, key=key), robust=True)
