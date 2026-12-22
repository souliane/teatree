"""What a card owes the admin channel after it is settled: a withdrawn card loses its buttons, an acted one says so."""

import datetime as dt
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.question_card import ACTED_NOTICE_KEY
from teatree.core.models import DeferredQuestion
from teatree.core.notify import NotifyKind, notify_user_outcome, resolve_owner_dm_backend
from teatree.core.notify_types import NotifyOptions
from teatree.core.owner_question_message import (
    NO_LONGER_NEEDED,
    REPLACED_KEY,
    closed_message,
    render_blocks,
    render_text,
    replace_root,
)

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

LOOKBACK = dt.timedelta(days=7)
PER_PASS = 10


def close_withdrawn_cards(backend: "MessagingBackend") -> int:
    """Edit each recently dismissed card still showing its buttons to say it no longer needs an answer."""
    withdrawn = (
        DeferredQuestion.objects.filter(dismissed_at__gte=timezone.now() - LOOKBACK)
        .exclude(slack_ts="")
        .exclude(evidence__has_key=REPLACED_KEY)
        .order_by("pk")[:PER_PASS]
    )
    rows = list(withdrawn)
    for row in rows:
        replace_root(row, closed_message(row, NO_LONGER_NEEDED), backend)
    return len(rows)


def refresh_posted_card(row: DeferredQuestion) -> None:
    """Edit *row*'s posted card to show what the row holds now, its buttons kept; a card not posted yet waits."""
    backend = resolve_owner_dm_backend()[0] if row.slack_ts else None
    if backend is not None:
        backend.update_message(
            channel=row.slack_channel, ts=row.slack_ts, text=render_text(row), blocks=render_blocks(row)
        )


def announce_acted_cards(backend: "MessagingBackend | None") -> int:
    """Send once the line each card the composer settled by recorded rules left; the ledger key keeps it to once."""
    acted = DeferredQuestion.objects.filter(
        answered_at__gte=timezone.now() - LOOKBACK, evidence__has_key=ACTED_NOTICE_KEY
    ).order_by("pk")[:PER_PASS]
    sent = 0
    for row in acted:
        outcome = notify_user_outcome(
            str(row.evidence[ACTED_NOTICE_KEY]),
            kind=NotifyKind.INFO,
            idempotency_key=f"card-acted:{row.stable_notify_ref}",
            audience=NotifyAudience.ADMIN_ESCALATION,
            options=NotifyOptions(backend=backend, factory_wide=True, linkify=False),
        )
        sent += int(outcome.sent)
    return sent
