"""Slack message-history reads: one message, one thread, and the cursor-walking page reader.

Split out of ``SlackBotBackend`` so the backend stays under the module-health LOC
cap. The Slack ``conversations.*`` reads do not stamp the ``channel`` field on each
message — it is the request parameter, not part of the response — so it is stamped
here for downstream consumers.
"""

from functools import partial

from teatree.backends.slack.pagination import PageGetter, PageLimit, walk_pages
from teatree.backends.slack.web_reads import Getter as TokenGetter
from teatree.backends.slack.web_reads import read_with_user_token_fallback
from teatree.types import RawAPIDict

_MAX_THREAD_PAGES = 40


def _walk_thread(get: PageGetter, channel: str, thread_ts: str) -> list[RawAPIDict]:
    params: dict[str, str | int] = {"channel": channel, "ts": thread_ts, "limit": 200}
    return walk_pages(
        get,
        "conversations.replies",
        params,
        limit=PageLimit(_MAX_THREAD_PAGES, f"thread {thread_ts} in {channel}"),
        strict=True,
    )


def read_single_message(*, get: PageGetter, channel: str, ts: str) -> RawAPIDict:
    """The message at exactly *ts*; a refusal raises, and an earlier message Slack returns in its place is absent."""
    if not channel or not ts:
        return {}
    params: dict[str, str | int] = {"channel": channel, "latest": ts, "inclusive": "true", "limit": 1}
    messages = walk_pages(
        get, "conversations.history", params, limit=PageLimit(1, channel, message_limit=1), strict=True
    )
    if not messages or messages[0].get("ts") != ts:
        return {}
    first = messages[0]
    first.setdefault("channel", channel)
    return first


def read_thread_replies(*, get: TokenGetter, channel: str, thread_ts: str, user_token: str = "") -> list[RawAPIDict]:
    """Return every message in the thread rooted at ``thread_ts``, ``channel`` stamped.

    The canonical thread-root read used by the answer pipeline's pre-post
    dedup and post-delivery verification: a reply re-parents to the root, so
    a read-back keyed on a non-root user-message ts misses it. A read Slack
    refuses raises :class:`SlackReadRefusedError` — ``[]`` only ever means an
    empty thread — and each caller decides what a refusal means to it. A
    channel the bot was never invited to is re-read through *user_token* when configured.
    """
    if not channel or not thread_ts:
        return []
    replies = read_with_user_token_fallback(
        # Some bot-path getters accept no token keyword; the retry must supply one.
        lambda auth: _walk_thread(get if not auth else partial(get, token=auth), channel, thread_ts),
        token="",
        user_token=user_token,
    )
    for reply in replies:
        reply.setdefault("channel", channel)
    return replies


__all__ = ["PageLimit", "read_single_message", "read_thread_replies", "walk_pages"]
