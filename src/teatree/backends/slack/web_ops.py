"""Single-call Slack Web API ops, split out of ``SlackBotBackend``.

The ``auth.test`` scope probe, the permalink read, and the channel self-join —
each a one-shot Web API call returning a scalar/body — factored into free
functions taking the backend's http client or ``get`` / ``post`` callable so
``bot.py`` stays under the module-health LOC cap. Each caller keeps its own
empty-credential guard, so these assume a usable token/channel.
"""

import logging
from typing import Protocol, cast

import httpx

from teatree.backends.slack.http import SlackHttpClient
from teatree.backends.slack.scopes import OAUTH_SCOPES_HEADER, attach_granted_scopes
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)


class Getter(Protocol):
    def __call__(self, method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict: ...


class Poster(Protocol):
    def __call__(self, method: str, payload: RawAPIDict, *, token: str = "", idempotent: bool = True) -> RawAPIDict: ...


def run_auth_test(http: SlackHttpClient, bot_token: str) -> RawAPIDict:
    """Return the ``auth.test`` body with granted scopes attached from ``X-OAuth-Scopes``.

    Slack reports the token's scopes in the response header, not the JSON body;
    they are attached under :data:`GRANTED_SCOPES_KEY` (native keys untouched) so a
    connector-preflight scope guard can read them.
    """
    body, scopes_header = http.post_with_header("auth.test", token=bot_token, json={}, header=OAUTH_SCOPES_HEADER)
    return attach_granted_scopes(body, scopes_header)


def read_bot_app_id(get: Getter, bot_id: str) -> str:
    """The Slack app *bot_id* belongs to (``bots.info``), or ``""`` when Slack does not say.

    ``auth.test`` names the bot but not its app. A refused or failed read leaves the id unknown, never raises:
    the caller treats an unknown app as unverifiable.
    """
    try:
        data = get("bots.info", {"bot": bot_id})
    except (httpx.HTTPError, ValueError):
        logger.debug("bots.info unreadable — the bot's app id stays unknown", exc_info=True)
        return ""
    bot = data.get("bot") if data.get("ok") else None
    app_id = bot.get("app_id") if isinstance(bot, dict) else None
    return app_id if isinstance(app_id, str) else ""


def run_auth_test_with_app_id(
    http: SlackHttpClient, bot_token: str, get: Getter, app_ids: dict[str, str]
) -> RawAPIDict:
    """The ``auth.test`` body plus the bot's ``app_id``, asked of ``bots.info`` once and kept in *app_ids*."""
    body = run_auth_test(http, bot_token)
    bot_id = body.get("bot_id")
    if isinstance(bot_id, str) and bot_id and (app_id := app_ids.get(bot_id) or read_bot_app_id(get, bot_id)):
        app_ids[bot_id] = app_id
        return {**body, "app_id": app_id}
    return body


def read_ext_shared(get: Getter, channel: str) -> bool | None:
    """Whether *channel* is a Slack-Connect externally-shared channel, or ``None`` when unknown.

    Resolved from ``conversations.info`` (``is_ext_shared`` / ``is_shared``) on the bot
    token, which can always READ channel metadata even where it cannot post. An
    ``ok:false`` answer (bad token, missing scope, channel not found, rate-limit) is
    ``None`` — membership unknown — so the token policy decides by operation class:
    reads fail safe to the bot, writes/reactions fail toward the user ``xoxp``.
    A transport failure (5xx, connection error) propagates out of *get* and aborts the
    call: conservative (no wrong-token send), but the call does not complete.
    """
    data = get("conversations.info", {"channel": channel})
    if not data.get("ok"):
        return None
    info = cast("RawAPIDict", data.get("channel") or {})
    return bool(info.get("is_ext_shared")) or bool(info.get("is_shared"))


_UNSHARED_FLAGS = ("is_ext_shared", "is_shared", "is_pending_ext_shared", "is_im", "is_mpim")


def read_unshared_channel(get: Getter, channel: str) -> bool:
    """Whether a fresh ``conversations.info`` read shows *channel* as a channel only this workspace holds.

    Every flag in :data:`_UNSHARED_FLAGS` must be present and false and the answer must name *channel*; a failed
    read, a missing field, a direct or group message, an org-wide share or a pending share is not unshared.
    """
    data = get("conversations.info", {"channel": channel})
    info = data.get("channel") if data.get("ok") else None
    if not isinstance(info, dict) or info.get("id") != channel or info.get("is_org_shared"):
        return False
    return all(info.get(flag) is False for flag in _UNSHARED_FLAGS)


def read_permalink(get: Getter, channel: str, ts: str) -> str:
    """Return the archive permalink for ``(channel, ts)`` or ``""``."""
    if not channel or not ts:
        return ""
    data = get("chat.getPermalink", {"channel": channel, "message_ts": ts})
    if not data.get("ok"):
        return ""
    permalink = data.get("permalink", "")
    return permalink if isinstance(permalink, str) else ""


def open_im_channel(post: Poster, user_id: str) -> str:
    """Open (or resolve) the IM channel id for *user_id* via ``conversations.open``; ``""`` on failure.

    The ``""`` collapses several unrelated causes — ``missing_scope``,
    ``user_not_found``, and a body Slack never saw — and the caller can only report
    the generic "conversations.open ok:false". Slack's own ``error``/``needed`` are
    logged here so the distinction survives, instead of being reconstructed by
    hand from a downstream symptom.
    """
    data = post("conversations.open", {"users": user_id})
    if not data.get("ok"):
        logger.warning(
            "conversations.open failed for user %r: error=%r needed=%r",
            user_id,
            data.get("error", "<no error field — the call never reached Slack>"),
            data.get("needed", ""),
        )
        return ""
    channel = cast("RawAPIDict", data.get("channel") or {})
    channel_id = channel.get("id")
    return channel_id if isinstance(channel_id, str) else ""


def join_conversation(post: Poster, channel: str) -> RawAPIDict:
    """Join the bot to a public channel via ``conversations.join`` (bot token).

    Returns the raw Slack body. ``ok:true`` is returned both on a fresh join and
    when the bot is already a member (Slack sets ``already_in_channel``), so callers
    treat the call as idempotent. A private or Slack-Connect channel rejects a
    self-join with an error in the body.
    """
    if not channel:
        return {}
    return post("conversations.join", {"channel": channel})
