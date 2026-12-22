"""The Slack thread the owner wrote in, read from Slack so the coordinator knows what "here" refers to."""

from collections.abc import Sequence

from teatree.agents.data_fence import clean_line, data_rule, fenced
from teatree.agents.live_framing import MAX_INPUT_BYTES
from teatree.core import backend_factory
from teatree.core.models import DeferredQuestion, Task
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.owner_dm.dashboard_channel import sender_identity
from teatree.types import RawAPIDict

MAX_MESSAGE_CHARS = 400
_INLINE_THREAD_BYTES = MAX_INPUT_BYTES // 4

_LABEL = "SLACK THREAD"


def slack_thread_lines(task: Task) -> tuple[str, ...]:
    """The complete Slack thread *task* answers, oldest first; nothing outside Slack."""
    context = task.slack_answer_context()
    return thread_lines(
        task, str(context.get("channel") or ""), str(context.get("slack_ts") or ""), task.ticket.requested_by
    )


def thread_lines(task: Task, channel: str, root: str, owner_key: str) -> tuple[str, ...]:
    """One complete Slack thread, oldest first, with *owner_key*'s messages marked as the owner's."""
    if not channel or not root:
        return ()
    backend = backend_factory.messaging_from_overlay(task.ticket.overlay or None)
    if backend is None:
        return (f"Slack thread {root} in channel {channel}: no Slack backend could read it",)
    messages = backend.fetch_thread_replies(channel=channel, thread_ts=root)
    if not messages:
        return (f"Slack thread {root} in channel {channel}: Slack returned no messages",)
    body = "\n".join(_message_line(message, channel, owner_key) for message in messages)
    complete_read: tuple[str, ...] = ()
    if len(body.encode()) > _INLINE_THREAD_BYTES:
        complete_read = (
            (
                f"Read the complete thread before acting with mcp__teatree__slack_thread_replies("
                f"channel={channel!r}, thread_ts={root!r}). All {len(messages)} original messages are available there; "
                "the live message envelope cannot carry the whole thread."
            ),
        )
        latest = _message_line(messages[-1], channel, owner_key)
        body = (
            latest if len(latest.encode()) <= _INLINE_THREAD_BYTES else "Read the full message bodies with that tool."
        )
    heading = f"Slack thread {root} in channel {channel} (oldest first, read by code from Slack; 'here' means it):"
    return (
        heading,
        *complete_read,
        f"{fenced(_LABEL, body)}\n{data_rule(_LABEL)}",
        *_withdrawn_card_lines(channel, root, messages),
        *_answered_card_lines(channel, root, messages),
    )


def _withdrawn_card_lines(channel: str, root: str, messages: Sequence[RawAPIDict]) -> tuple[str, ...]:
    """One line per card of this thread withdrawn with no answer: the owner's reply on it has no other reader."""
    cards = DeferredQuestion.objects.filter(
        slack_channel=channel,
        slack_ts__in=_posted(root, messages),
        answered_at__isnull=True,
        dismissed_at__isnull=False,
    ).order_by("slack_ts", "pk")
    return tuple(
        f"Card #{card.pk} in this thread was withdrawn without the owner's answer"
        f" ({clean_line(card.dismissed_reason or 'no reason recorded', MAX_MESSAGE_CHARS)})."
        f' It asked: "{clean_line(card.question, MAX_MESSAGE_CHARS)}".'
        " If the owner's reply answers it, act on their words; if it still needs them, ask it again as a new card."
        for card in cards
    )


def _answered_card_lines(channel: str, root: str, messages: Sequence[RawAPIDict]) -> tuple[str, ...]:
    """One line per card of this thread the owner answered: their answer is the decision, its text builds nothing."""
    cards = DeferredQuestion.objects.filter(
        slack_channel=channel, slack_ts__in=_posted(root, messages), answered_at__isnull=False
    ).order_by("slack_ts", "pk")
    return tuple(
        f"Card #{card.pk} answered {clean_line(card.answer_text, MAX_MESSAGE_CHARS)}: build nothing from its text."
        for card in cards
    )


def _posted(root: str, messages: Sequence[RawAPIDict]) -> set[str]:
    return {root, *(str(message.get("ts") or "") for message in messages)}


def _message_line(message: RawAPIDict, channel: str, owner_key: str) -> str:
    return f"{message.get('ts', '?')} {_speaker(message, channel, owner_key)}: {_text(message)}"


def _speaker(message: RawAPIDict, channel: str, owner_key: str) -> str:
    user = str(message.get("user") or "")
    if message.get("bot_id"):
        return f"bot {user}".strip()
    if user and owner_key and canonical_operator_key(sender_identity(channel, user)) == owner_key:
        return "owner"
    return f"user {user}" if user else "unknown sender"


def _text(message: RawAPIDict) -> str:
    return clean_line(str(message.get("text") or "(no text)"), None)
