"""Record inbound bot-DM user messages and the owner's channel @-mentions as ``PendingChatInjection`` rows.

One row per unique Slack ``ts``, carrying the event's ``thread_ts`` — a reply's only
piece of binding identity, which :mod:`teatree.loop.question_binding` joins on to find
the question it answers. The reactive Slack-answer cycle is the rows' consumer. Every
writer goes through :meth:`SlackDmRecorder.record_events`: the receiver's live hot
path, the listener-downtime catch-up, and the inbox drain of the JSONL queue.

Three write-side filters apply, so the consumer inherits them without re-implementing:

* :func:`teatree.loop.owner_identity.reaches_the_answer_cycle` keeps an admin's DM or mention, a colleague's DM,
    and a stranger's DM, which the cycle refuses once. A mention by anyone but an admin is dropped. Its row
    carries the channel and the thread root, so the answer cycle replies in that thread.

* :func:`teatree.loop.scanners.slack_self_filter.filter_self_messages` drops the bot's
    OWN outbound DMs, keyed on the bot's resolved identity.
* An app-posted reply survives only when its Slack thread holds a recorded
    card addressed to that author. Other app posts cannot enter the reactive work queue.

Fail-closed (the identity filter only): when the bot's own identity cannot be resolved,
:func:`filter_self_messages` returns ``None`` and nothing is recorded — better silent
than spawning ``t3:answerer`` sub-agents against the bot's own traffic. The operator's
events of that call stay in ``retry_events``, so the queue drain keeps them for the next tick.
"""

import logging
from dataclasses import dataclass, field
from operator import itemgetter

from django.db.models import Q

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.core.models.thread_binding import ThreadBinding
from teatree.loop.owner_grant_recorder import OwnerMessage, record_owner_message
from teatree.loop.owner_identity import is_direct_message, mentioned_user_ids, reaches_the_answer_cycle
from teatree.loop.question_binding import cards_in_thread, is_question_addressee
from teatree.loop.scanners.slack_self_filter import (
    OwnSlackIdentity,
    filter_self_messages,
    is_on_behalf_posted,
    resolve_own_identity,
)
from teatree.types import RawAPIDict
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)


def _str_field(event: RawAPIDict, key: str) -> str:
    value = event.get(key)
    return value if isinstance(value, str) else ""


def _event_ts(event: RawAPIDict) -> str:
    return _str_field(event, "ts") or _str_field(event, "event_ts")


def _event_thread_ts(event: RawAPIDict) -> str:
    """The thread root this message replies to; ``""`` for a top-level message or a thread's own root."""
    thread_ts = _str_field(event, "thread_ts")
    return "" if thread_ts == _event_ts(event) else thread_ts


def is_app_mention(event: RawAPIDict) -> bool:
    return event.get("type") == "app_mention"


def is_answer_cycle_message(event: RawAPIDict, backend: MessagingBackend | None) -> bool:
    return is_direct_message(event) or is_app_mention(event) or _replies_in_a_followed_thread(event, backend)


def follows_thread(channel: str, root: str) -> bool:
    """The bot took part in the thread: it is bound to a ticket, a card the bot posted, or one the cycle handled."""
    return (
        ThreadBinding.objects.filter(channel=channel, thread_ts=root).exists()
        or DeferredQuestion.objects.filter(slack_channel=channel, slack_ts=root).exists()
        or PendingChatInjection.objects.filter(channel=channel, loop_replied_at__isnull=False)
        .filter(Q(thread_ts=root) | Q(slack_ts=root))
        .exists()
    )


def followed_threads(limit: int) -> list[tuple[str, str]]:
    """``(channel, root)`` of the threads the bot follows: pending cards first, then the newest; at most *limit*."""
    cards = (
        DeferredQuestion.owner_pending()
        .exclude(slack_ts="")
        .order_by("-slack_ts")
        .values_list("slack_channel", "slack_ts")[:limit]
    )
    bound = ThreadBinding.objects.order_by("-thread_ts").values_list("channel", "thread_ts")[:limit]
    handled = (
        PendingChatInjection.objects.filter(loop_replied_at__isnull=False)
        .order_by("-received_at")
        .values_list("channel", "thread_ts", "slack_ts")[:limit]
    )
    others = {*bound, *((channel, thread or ts) for channel, thread, ts in handled)}
    ordered = [*cards, *sorted(others, key=itemgetter(1), reverse=True)]
    return list(dict.fromkeys(ordered))[:limit]


def _replies_in_a_followed_thread(event: RawAPIDict, backend: MessagingBackend | None) -> bool:
    """One that mentions the bot is left to its ``app_mention`` twin; with no identity yet, the recorder holds it."""
    root = _event_thread_ts(event)
    if event.get("type") != "message" or not root or is_direct_message(event):
        return False
    identity = resolve_own_identity(backend) if backend is not None else None
    if identity is None:
        return True
    if identity.user_id in mentioned_user_ids(_str_field(event, "text")):
        return False
    return event.get("parent_user_id") == identity.user_id or follows_thread(_str_field(event, "channel"), root)


@dataclass(slots=True)
class SlackDmRecorder:
    """Persist each new bot-DM user message, idempotent on ``(overlay, ts)``.

    A resolved bot identity is cached for the recorder's lifetime; an unresolved one is
    re-probed on the next call.
    """

    backend: MessagingBackend
    overlay: str = ""
    _cached_identity: OwnSlackIdentity | None = field(default=None, init=False, repr=False)
    retry_events: list[RawAPIDict] = field(default_factory=list, init=False, repr=False)
    awaits_identity: bool = field(default=False, init=False, repr=False)

    def _identity(self) -> OwnSlackIdentity | None:
        if self._cached_identity is None:
            self._cached_identity = resolve_own_identity(self.backend)
        return self._cached_identity

    def record_events(self, events: list[RawAPIDict], *, log_ignored: bool = True) -> int:
        """Record each DM in *events* that survives the write-side filters; return the NEW rows."""
        self.retry_events = []
        dms = filter_self_messages(events, self._identity())
        self.awaits_identity = dms is None
        if dms is None:
            warn_throttled(
                logger, "slack-dm-recorder-identity", "Slack DMs not recorded: the bot identity is unresolved"
            )
            self.retry_events = [event for event in events if self.admits(event)]
            return 0
        recorded = 0
        for event in dms:
            if not self.admits(event):
                continue
            app_posted = is_on_behalf_posted(event)
            if (
                app_posted
                and PendingChatInjection.objects.filter(overlay=self.overlay, slack_ts=_event_ts(event)).exists()
            ):
                continue
            try:
                addressee_card_reply = app_posted and self._addressee_card_reply(event)
            except Exception:
                logger.exception("Slack thread read failed for DM event %s; retrying", _event_ts(event))
                self.retry_events.append(event)
                continue
            if app_posted and not addressee_card_reply:
                if log_ignored and _event_thread_ts(event):
                    logger.info("Slack reply %s ignored: posted through an app token", _event_ts(event))
                continue
            recorded += self._record_one(event)
        return recorded

    def admits(self, event: RawAPIDict) -> bool:
        return reaches_the_answer_cycle(event, self.backend, mention=is_app_mention(event))

    def _addressee_card_reply(self, event: RawAPIDict) -> bool:
        thread_ts = _event_thread_ts(event)
        user_id = _str_field(event, "user")
        if not thread_ts or not user_id or event.get("bot_id"):
            return False
        cards, _ = cards_in_thread(
            channel=_str_field(event, "channel"),
            thread_ts=thread_ts,
            before_ts=_event_ts(event),
            backend=self.backend,
        )
        return any(
            card.is_pending
            and card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
            and is_question_addressee(card, user_id, self.backend)
            for card in cards
        )

    def _record_one(self, event: RawAPIDict) -> bool:
        ts = _event_ts(event)
        body = _str_field(event, "text")
        if not ts or not body.strip():
            return False
        try:
            row = PendingChatInjection.record(
                channel=_str_field(event, "channel"),
                slack_ts=ts,
                text=body,
                overlay=self.overlay,
                context=DmContext(
                    user_id=_str_field(event, "user"),
                    thread_ts=_event_thread_ts(event),
                    bot_mention=is_app_mention(event),
                ),
            )
        except Exception:
            logger.exception("SlackDmRecorder failed on DM event %s; retrying", ts)
            self.retry_events.append(event)
            return False
        if row is not None:
            message = OwnerMessage(
                user=_str_field(event, "user"),
                channel=_str_field(event, "channel"),
                ts=ts,
                thread_ts=_event_thread_ts(event),
                text=body,
            )
            record_owner_message(overlay=self.overlay, backend=self.backend, message=message)
        return row is not None
