"""Slack Web API read+parse helpers, split out of ``SlackBotBackend``.

The channel-history poll, user-id lookup, and message-reactions read — each a
``conversations.*`` / ``users.*`` / ``reactions.get`` call plus its response
parsing — factored into free functions taking the backend's ``get`` callable
(the same seam ``dm_history`` uses) so ``bot.py`` stays under the module-health
LOC cap. The backend selects the first token; a bot membership refusal can
retry with its configured user token. Connect routing stays on the backend.
"""

import re
from collections.abc import Callable
from functools import partial
from typing import Protocol, cast

from teatree.backends.slack.bot_errors import GLOBAL_TOKEN_FAILURES, SlackReadRefusedError
from teatree.backends.slack.pagination import PageLimit, next_cursor, walk_pages
from teatree.core.backend_protocols import CLOSED_CHANNEL_ERROR_CODES
from teatree.types import ChannelReadRefusedError, RawAPIDict, ScannerError
from teatree.utils.slack_links import is_slack_user_id

# Bounds the members walk at ~10k users so a lookup of a genuinely-absent handle
# terminates rather than paging an entire enterprise workspace.
_MAX_USER_PAGES = 50
_USERGROUP_ID = re.compile(r"S[A-Z0-9]{8,}")


class Getter(Protocol):
    def __call__(self, method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict: ...


class SlackUserDirectoryUnreadableError(RuntimeError):
    pass


def read_with_user_token_fallback(
    read: Callable[[str], list[RawAPIDict]], *, token: str, user_token: str
) -> list[RawAPIDict]:
    try:
        return read(token)
    except (SlackReadRefusedError, ChannelReadRefusedError) as refused:
        # Thread and history readers use distinct exceptions for the same Slack code.
        if not user_token or token == user_token or refused.error_code not in CLOSED_CHANNEL_ERROR_CODES:
            raise
        return read(user_token)


def read_channel_history_or_refuse(
    *, get: Getter, channel: str, token: str, user_token: str = "", limit: int = 50
) -> list[RawAPIDict]:
    """Read one channel, retrying a bot membership refusal as the user when possible."""
    return read_with_user_token_fallback(
        lambda auth: _read_channel_history(get=get, channel=channel, token=auth, limit=limit, refuse=True),
        token=token,
        user_token=user_token,
    )


def read_channel_history(*, get: Getter, channel: str, token: str, limit: int = 50) -> list[RawAPIDict]:
    """Return the most recent *limit* messages in *channel*, ``channel`` stamped.

    Used by :class:`SlackBroadcastsScanner` to poll review-broadcast channels for
    MR URLs. This is a "read taken as the post" — the scanner will later react on
    these messages — so the caller passes the WRITE-op token: on a Slack-Connect
    channel the bot token is rejected for *both* history reads and reactions with
    ``mcp_externally_shared_channel_restricted``, so a bot-token read would return
    empty and silently drop every broadcast; the WRITE token keeps read-token ==
    post-token. A global token failure (auth / missing scope / rate limit /
    deactivated) raises :class:`ScannerError` so the dispatcher records it and DMs
    the user; a channel-scoped failure returns ``[]`` so one slow channel
    never breaks the scan loop. ``channel`` is stamped on each message so
    downstream consumers don't have to thread it back in. An interactive caller that
    must distinguish "empty" from "unreadable" uses
    :func:`read_channel_history_or_refuse` instead.
    """
    return _read_channel_history(get=get, channel=channel, token=token, limit=limit, refuse=False)


def _read_channel_history(
    *,
    get: Getter,
    channel: str,
    token: str,
    limit: int,
    refuse: bool,
) -> list[RawAPIDict]:
    count = max(1, min(limit, 200))
    method = "conversations.history"
    try:
        messages = walk_pages(
            partial(get, token=token),
            method,
            {"channel": channel, "limit": count},
            limit=PageLimit(count + 1, channel, message_limit=count),
            strict=True,
        )
    except SlackReadRefusedError as exc:
        error = exc.error_code
    else:
        for message in messages:
            message.setdefault("channel", channel)
        return messages
    if error in GLOBAL_TOKEN_FAILURES:
        raise ScannerError(
            scanner="slack_broadcasts",
            error_class=GLOBAL_TOKEN_FAILURES[error],
            detail=f"{method} on {channel}: {error}",
        )
    if refuse:
        raise ChannelReadRefusedError(channel, error)
    return []


def read_reactions(*, get: Getter, channel: str, ts: str, token: str) -> list[str]:
    """Return the emoji names currently set on a message."""
    data = get(
        "reactions.get",
        {"channel": channel, "timestamp": ts},
        token=token,
    )
    if not data.get("ok"):
        return []
    message = cast("RawAPIDict", data.get("message") or {})
    reactions = message.get("reactions")
    if not isinstance(reactions, list):
        return []
    names: list[str] = []
    for raw_reaction in reactions:
        if not isinstance(raw_reaction, dict):
            continue
        reaction = cast("RawAPIDict", raw_reaction)
        name = reaction.get("name")
        if isinstance(name, str):
            names.append(name)
    return names


def _match_member_id(members: object, name: str) -> str:
    """The id of the first member whose ``name``/``real_name`` equals *name*, else ``""``."""
    if not isinstance(members, list):
        return ""
    for raw_member in members:
        if not isinstance(raw_member, dict):
            continue
        member = cast("RawAPIDict", raw_member)
        if member.get("name") == name or member.get("real_name") == name:
            user_id = member.get("id")
            if isinstance(user_id, str):
                return user_id
    return ""


def resolve_user_id(*, get: Getter, handle: str) -> str:
    """Look up a Slack user id from a handle (``@alice`` or ``alice``)."""
    clean = handle.lstrip("@")
    if not clean:
        return ""
    data = get("users.lookupByEmail", {"email": clean}) if "@" in clean else {}
    if data.get("ok"):
        user = cast("RawAPIDict", data.get("user") or {})
        user_id = user.get("id")
        if isinstance(user_id, str):
            return user_id
    # Fallback: list users and match by name, cursor-following every page so a
    # handle past the first page is not reported "not found". The loop scanners
    # cache the result via ``functools.lru_cache`` upstream.
    cursor: str | None = None
    for _ in range(_MAX_USER_PAGES):
        params: dict[str, str | int] = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        listing = get("users.list", params)
        matched = _match_member_id(listing.get("members"), clean)
        if matched:
            return matched
        cursor = next_cursor(listing)
        if cursor is None:
            return ""
    return ""


def resolve_unique_active_user_id(*, get: Getter, handle: str) -> str:
    clean = handle.strip().lstrip("@").casefold()
    if not clean:
        return ""
    matches: set[str] = set()
    cursor: str | None = None
    for _ in range(_MAX_USER_PAGES):
        params: dict[str, str | int] = {"limit": 200}
        if cursor:
            params["cursor"] = cursor
        listing = get("users.list", params)
        members = listing.get("members")
        if listing.get("ok") is not True or not isinstance(members, list):
            msg = "Slack user directory could not be read"
            raise SlackUserDirectoryUnreadableError(msg)
        for raw_member in members:
            if isinstance(raw_member, dict) and (user_id := _active_directory_match(raw_member, clean)):
                matches.add(user_id)
        cursor = next_cursor(listing)
        if cursor is None:
            return next(iter(matches)) if len(matches) == 1 else ""
    return ""


def _active_directory_match(member: RawAPIDict, clean: str) -> str:
    if (
        member.get("deleted") is not False
        or any(member.get(flag) is not False for flag in ("is_bot", "is_restricted", "is_ultra_restricted"))
        or member.get("is_app_user") is True
    ):
        return ""
    profile = member.get("profile")
    names = (member.get("name"), member.get("real_name"))
    if isinstance(profile, dict):
        names += (profile.get("display_name"),)
    user_id = member.get("id")
    if not any(isinstance(name, str) and name.casefold() == clean for name in names) and not (
        is_slack_user_id(user_id) and user_id.casefold() == clean
    ):
        return ""
    return user_id if is_slack_user_id(user_id) else ""


def resolve_usergroup_id(*, get: Getter, handle: str) -> str:
    """Look up a Slack user-group id from its handle (``@team`` or ``team``); an id passes through."""
    clean = handle.lstrip("@")
    if _USERGROUP_ID.fullmatch(clean):
        return clean
    if not clean:
        return ""
    listing = get("usergroups.list", {})
    groups = listing.get("usergroups") if listing.get("ok") else None
    if not isinstance(groups, list):
        return ""
    for raw_group in groups:
        if not isinstance(raw_group, dict):
            continue
        group = cast("RawAPIDict", raw_group)
        group_id = group.get("id")
        if group.get("handle") == clean and isinstance(group_id, str):
            return group_id
    return ""


def is_human_user(*, get: Getter, user_id: str) -> bool:
    if user_id.startswith("B") or user_id == "USLACKBOT":
        return False
    data = get("users.info", {"user": user_id})
    user = data.get("user")
    if (
        data.get("ok") is not True
        or not isinstance(user, dict)
        or user.get("id") != user_id
        or type(user.get("is_bot")) is not bool
        or type(user.get("is_app_user", False)) is not bool
    ):
        msg = "Slack user identity could not be read"
        raise SlackUserDirectoryUnreadableError(msg)
    return user["is_bot"] is False and user.get("is_app_user") is not True
