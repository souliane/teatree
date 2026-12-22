"""How many bot messages the owner DM holds, by UTC day and by the ledger row that sent each."""

import datetime as dt
from collections import Counter

from teatree.core.backend_protocols import MessagingBackend, MessagingReadRefusedError
from teatree.core.modelkit.dm_channel_policy import signal_of
from teatree.core.models import BotPing, TicketDmPost
from teatree.types import RawAPIDict, ts_seconds

CENSUS_HISTORY_LIMIT = 200


def census_timestamp(value: object) -> float | None:
    try:
        return ts_seconds(str(value), strict=True)
    except (TypeError, ValueError, OverflowError):
        return None


def census_history(
    backend: MessagingBackend, channel: str, cutoff: dt.datetime
) -> tuple[list[RawAPIDict], dict[str, RawAPIDict]]:
    roots = backend.fetch_channel_history_or_refuse(channel=channel, limit=CENSUS_HISTORY_LIMIT)
    messages = {str(message["ts"]): message for message in roots if message.get("ts")}
    for root in roots:
        root_ts = root.get("ts")
        if not root_ts or not root.get("reply_count"):
            continue
        latest = census_timestamp(root.get("latest_reply"))
        if latest is not None and latest < cutoff.timestamp():
            continue
        try:
            replies = backend.fetch_thread_replies(channel=channel, thread_ts=str(root_ts))
        except MessagingReadRefusedError as exc:
            if not exc.proves_deletion:
                raise
            continue
        for reply in replies:
            if reply.get("ts"):
                messages[str(reply["ts"])] = reply
    return roots, messages


def census_counts(
    channel: str, messages: dict[str, RawAPIDict], cutoff: dt.datetime, until: dt.datetime
) -> Counter[tuple[str, str]]:
    pings = {
        row.posted_ts: signal_of(row.idempotency_key)
        for row in BotPing.objects.filter(channel_ref=channel, posted_ts__in=messages)
    }
    ticket_posts = set(
        TicketDmPost.objects.filter(channel=channel, slack_ts__in=messages).values_list("slack_ts", flat=True)
    )
    counts: Counter[tuple[str, str]] = Counter()
    for ts, message in messages.items():
        if not message.get("bot_id"):
            continue
        try:
            timestamp = dt.datetime.fromtimestamp(ts_seconds(ts, strict=True), tz=dt.UTC)
        except (ValueError, OverflowError, OSError):
            continue
        if cutoff <= timestamp <= until:
            category = pings.get(ts) or ("ticket-thread" if ts in ticket_posts else "unledgered")
            counts[timestamp.date().isoformat(), category] += 1
    return counts
