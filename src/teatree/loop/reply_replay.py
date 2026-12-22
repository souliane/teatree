"""A reply in a waiting card's thread whose first binding was skipped is bound again.

The live Slack-answer cycle binds a reply once, when it first claims the row. This pass joins the
replies that cycle already claimed (the last day, after the card, under the card's ts or its ticket
root) onto the cards still waiting and runs the same binder again. Each (card, reply) pair is read
once and recorded as an audit row, so a reply that binds nothing never costs a second reading.
"""

import datetime as dt
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from django.utils import timezone

from teatree.core.models import PendingChatInjection, TicketDmPost
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_actions import is_action_question
from teatree.loop.inbound_reading import InboundReader, memoized_reader, read_inbound
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer, bind_reply, is_question_addressee
from teatree.loop.tick_budget import pass_spent

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.backend_protocols import MessagingBackend

type MessagingResolver = Callable[[str], MessagingBackend | None]

REPLAY_WINDOW: Final = dt.timedelta(hours=24)
REPLAYED_AUDIT_ACTION: Final = "reply_replayed"
_RESOLVER: Final = "reply_replay"
logger = logging.getLogger(__name__)


def replay_card_replies(
    *,
    messaging_resolver: MessagingResolver | None = None,
    reader: InboundReader | None = None,
    now: dt.datetime | None = None,
) -> int:
    """Bind again every addressee reply a waiting card's thread holds; the count of cards it answered."""
    since = (now or timezone.now()) - REPLAY_WINDOW
    replies = PendingChatInjection.objects.filter(
        received_at__gte=since, loop_replied_at__isnull=False, thread_ts__gt=""
    )
    if not replies.exists():
        return 0
    resolver = messaging_resolver or _default_resolver
    read = memoized_reader(reader or read_inbound)
    answered = 0
    for card in _waiting_cards():
        if pass_spent():
            break
        for reply in _thread_replies(card, replies):
            outcome = _replay(card, reply, resolver, read)
            if outcome is None:
                continue
            _record_replayed(card, reply)
            if outcome:
                answered += 1
                break
    return answered


def _waiting_cards() -> list[DeferredQuestion]:
    cards = DeferredQuestion.pending().exclude(slack_ts="").exclude(slack_channel="").exclude(audits__action="answered")
    return [card for card in cards if not is_action_question(card)]


def _thread_replies(card: DeferredQuestion, replies: "QuerySet[PendingChatInjection]") -> list[PendingChatInjection]:
    roots = {card.slack_ts, *TicketDmPost.objects.filter(question=card).values_list("thread__root_ts", flat=True)}
    replayed = card.audits.filter(action=REPLAYED_AUDIT_ACTION).values_list("note", flat=True)
    return list(
        replies.filter(channel=card.slack_channel, thread_ts__in=roots - {""}, slack_ts__gt=card.slack_ts)
        .exclude(slack_ts__in=replayed)
        .order_by("received_at", "pk")
    )


def _replay(
    card: DeferredQuestion, reply: PendingChatInjection, resolver: MessagingResolver, read: InboundReader
) -> bool | None:
    """Whether the replay answered *card*; ``None`` when it could not run, so the pair is tried again."""
    try:
        backend = resolver(reply.overlay)
        if backend is None:
            return None
        if not is_question_addressee(card, reply.user_id, backend):
            return False
        bound = bind_reply(reply, reader=read, backend=backend, quiet=True)
        if not isinstance(bound, BoundAnswer) or bound.question.pk != card.pk:
            return False
        return apply_bound_answer(bound, backend=backend)
    except Exception:
        logger.warning(
            "Replaying reply %s on card %s failed; the next pass tries again", reply.slack_ts, card.pk, exc_info=True
        )
        return None


def _record_replayed(card: DeferredQuestion, reply: PendingChatInjection) -> None:
    DeferredQuestionAudit.objects.create(
        question=card, action=REPLAYED_AUDIT_ACTION, note=reply.slack_ts, resolver_id=_RESOLVER
    )


def _default_resolver(overlay: str) -> "MessagingBackend | None":
    from teatree.core.backend_factory import messaging_from_overlay

    return messaging_from_overlay(overlay or None)


__all__ = ["REPLAYED_AUDIT_ACTION", "REPLAY_WINDOW", "replay_card_replies"]
