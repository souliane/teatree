"""Thread read-back for the Slack-answer pipeline.

A reply posted under a message that is itself a thread reply re-parents to the thread ROOT (standard Slack
semantics), so the read-back is keyed on the thread the message was recorded in
(:attr:`~teatree.loop.slack_answer.orchestration.WorkOrigin.answer_root`). These functions are the one read-back both
the dedup check and the post-delivery verification use.
"""

import logging
import re
from dataclasses import dataclass
from decimal import Decimal

from teatree.backends.slack.self_identity import is_self_authored, resolve_own_identity
from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)
_SLACK_TS = re.compile(r"^[0-9]{1,15}\.[0-9]{1,9}$")


@dataclass(frozen=True, slots=True)
class ExpectedReply:
    ts: str | None
    text: str


def _timestamp(value: object) -> Decimal | None:
    if not isinstance(value, str) or _SLACK_TS.fullmatch(value) is None:
        return None
    return Decimal(value)


def bot_reply_present_in_thread(
    backend: MessagingBackend,
    *,
    channel: str,
    thread_root: str,
    after_ts: str | None = None,
    expected_ts: str | ExpectedReply | None = None,
) -> bool:
    return (
        bot_reply_match_in_thread(
            backend, channel=channel, thread_root=thread_root, after_ts=after_ts, expected_ts=expected_ts
        )
        is not None
    )


def bot_reply_match_in_thread(
    backend: MessagingBackend,
    *,
    channel: str,
    thread_root: str,
    after_ts: str | None = None,
    expected_ts: str | ExpectedReply | None = None,
) -> str | None:
    """The matching bot reply timestamp under *thread_root*, if confirmed.

    Reads the thread root's replies and tests each against the bot's own
    ``after_ts`` binds dedup to the current inbound turn; ``expected_ts``
    binds post-delivery verification to the exact reply Slack accepted. An
    older answer in the same thread must never acknowledge a new question.
    Conservative on uncertainty — invalid timestamps, unresolved identity,
    empty reads, and read failures all report ``None``.
    """
    floor = _timestamp(after_ts) if after_ts is not None else None
    expected_value = expected_ts.ts if isinstance(expected_ts, ExpectedReply) else expected_ts
    expected_text = expected_ts.text if isinstance(expected_ts, ExpectedReply) else None
    expected = _timestamp(expected_value) if expected_value is not None else None
    if (after_ts is not None and floor is None) or (expected_value is not None and expected is None):
        return None
    identity = resolve_own_identity(backend)
    if identity is None:
        logger.warning("Bot identity unresolved; cannot confirm reply under %s/%s", channel, thread_root)
        return None
    try:
        replies = backend.fetch_thread_replies(channel=channel, thread_ts=thread_root)
    except Exception as exc:  # noqa: BLE001 — a read raise must never break the cycle
        logger.warning("Thread read-back raised for %s/%s: %s", channel, thread_root, exc)
        return None
    for reply in replies:
        if not is_self_authored(reply, identity):
            continue
        if expected_text is not None and reply.get("text") != expected_text:
            continue
        if floor is None and expected is None:
            return str(reply.get("ts") or "")
        reply_time = _timestamp(reply.get("ts"))
        if reply_time is None or (floor is not None and reply_time <= floor):
            continue
        if expected is None or reply_time == expected:
            return str(reply["ts"])
    return None


__all__ = ["bot_reply_match_in_thread", "bot_reply_present_in_thread"]
