"""The bot's conversations read back over the window: every admin's DM, and the threads the bot follows."""

import logging
from collections.abc import Callable
from typing import cast

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.backends.slack.dm_history import PageLimit, walk_pages
from teatree.backends.slack.self_identity import OwnSlackIdentity, is_self_authored, is_thread_root
from teatree.slack_catchup.window import CatchUpRefusedError, CatchUpWindow
from teatree.types import RawAPIDict, ts_seconds

logger = logging.getLogger(__name__)

#: 20 pages of 200, well above a busy week.
_HISTORY_PAGE_CAP = 20
_REPLY_PAGE_CAP = 40
_DM_LIST_PAGE_CAP = 10
_PAGE_SIZE = 200

type Getter = Callable[..., RawAPIDict]


def owner_reactions(message: RawAPIDict, *, owner: str, channel: str) -> list[RawAPIDict]:
    """Each reaction the owner holds on *message*, as the ``reaction_added`` event Slack would have sent."""
    reactions = message.get("reactions")
    if not isinstance(reactions, list) or not owner:
        return []
    events: list[RawAPIDict] = []
    for raw in reactions:
        reaction = cast("RawAPIDict", raw) if isinstance(raw, dict) else {}
        users = reaction.get("users")
        name = reaction.get("name")
        if isinstance(name, str) and isinstance(users, list) and owner in users:
            events.append(
                {
                    "type": "reaction_added",
                    "user": owner,
                    "reaction": name,
                    "item": {"type": "message", "channel": channel, "ts": message.get("ts")},
                }
            )
    return events


def _history(get: Getter, channel: str, window: CatchUpWindow) -> list[RawAPIDict]:
    messages = walk_pages(
        get,
        "conversations.history",
        {
            "channel": channel,
            "oldest": window.oldest_ts,
            "latest": f"{window.end:.6f}",
            "inclusive": "true",
            "limit": _PAGE_SIZE,
        },
        limit=PageLimit(_HISTORY_PAGE_CAP, f"channel {channel}"),
        strict=True,
    )
    return sorted(messages, key=lambda m: ts_seconds(m.get("ts")))


def _replies(get: Getter, channel: str, root: str, window: CatchUpWindow) -> list[RawAPIDict]:
    try:
        replies = walk_pages(
            get,
            "conversations.replies",
            {
                "channel": channel,
                "ts": root,
                "oldest": window.start_ts,
                "latest": f"{window.end:.6f}",
                "limit": _PAGE_SIZE,
            },
            limit=PageLimit(_REPLY_PAGE_CAP, f"thread {root} in {channel}"),
            strict=True,
        )
    except SlackReadRefusedError as refused:
        if not refused.proves_gone(channel):
            raise
        logger.warning("Slack catch-up skips gone thread %s/%s: %s", channel, root, refused.error_code)
        return []
    return sorted((reply for reply in replies if reply.get("ts") != root), key=lambda m: ts_seconds(m.get("ts")))


def _active_root(message: RawAPIDict, window: CatchUpWindow) -> str:
    return (
        str(message["ts"])
        if is_thread_root(message) and ts_seconds(message.get("latest_reply")) >= window.start
        else ""
    )


def _dm_message_events(
    message: RawAPIDict, *, channel: str, owner: str, window: CatchUpWindow, identity: OwnSlackIdentity
) -> list[RawAPIDict]:
    events: list[RawAPIDict] = []
    if window.includes(message.get("ts")) and not is_self_authored(message, identity):
        events.append({**message, "type": "message", "channel_type": "im", "channel": channel})
    events.extend(owner_reactions(message, owner=owner, channel=channel))
    return events


def dm_events(
    backend: SlackBotBackend, *, channel: str, owner: str, window: CatchUpWindow, identity: OwnSlackIdentity
) -> list[RawAPIDict]:
    """Every event the window holds in the bot DM *channel* with *owner*, oldest first."""
    events: list[RawAPIDict] = []
    for message in _history(backend.get, channel, window):
        events.extend(_dm_message_events(message, channel=channel, owner=owner, window=window, identity=identity))
        if root := _active_root(message, window):
            for reply in _replies(backend.get, channel, root, window):
                events.extend(_dm_message_events(reply, channel=channel, owner=owner, window=window, identity=identity))
    return events


def admin_dm_channels(
    backend: SlackBotBackend, *, owner: str, is_admin: Callable[[str], bool] | None
) -> dict[str, str]:
    """The bot DM channel of *owner* and of every other admin who has one, each mapped to that admin."""
    channel = backend.open_dm(owner) if owner else ""
    if not channel:
        msg = f"no bot DM channel resolves for the owner {owner!r}"
        raise CatchUpRefusedError(msg)
    channels = {channel: owner}
    if is_admin is None:
        return channels
    listed = walk_pages(
        backend.get,
        "conversations.list",
        {"types": "im", "limit": _PAGE_SIZE},
        limit=PageLimit(_DM_LIST_PAGE_CAP, "bot DM channels", items_key="channels"),
        strict=True,
    )
    for dm in listed:
        dm_id, partner = dm.get("id"), dm.get("user")
        if isinstance(dm_id, str) and isinstance(partner, str) and dm_id not in channels and is_admin(partner):
            channels[dm_id] = partner
    return channels


def thread_events(
    backend: SlackBotBackend,
    *,
    admin_channel: str,
    threads: tuple[tuple[str, str], ...],
    window: CatchUpWindow,
    identity: OwnSlackIdentity,
) -> list[RawAPIDict]:
    """Every reply the window holds under a root active in *admin_channel*, or in a followed ``(channel, root)``."""
    active = [
        (admin_channel, root)
        for message in (_history(backend.get, admin_channel, window) if admin_channel else [])
        if (root := _active_root(message, window))
    ]
    return [
        {**reply, "type": "message", "channel": channel, "thread_ts": root}
        for channel, root in dict.fromkeys([*active, *threads])
        for reply in _replies(backend.get, channel, root, window)
        if window.includes(reply.get("ts")) and not is_self_authored(reply, identity)
    ]
