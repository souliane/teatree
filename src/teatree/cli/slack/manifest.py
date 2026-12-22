"""Slack app-manifest helpers — build, compare, and call the Slack manifest API.

Extracted from :mod:`teatree.cli.slack.setup` to keep that module under the
LOC ceiling.
"""

import json
import urllib.parse
from typing import Any

import httpx

from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.backends.slack.socket_mode import DM_ONLY_SOCKET_EVENTS, REQUIRED_SOCKET_EVENTS

type SlackManifest = dict[str, Any]

_CONFIG_TOKEN_REF = "teatree/slack-app-config-token"  # noqa: S105 — pass key name, not a secret
_CONFIG_REFRESH_REF = "teatree/slack-app-config-refresh"


class SlackManifestError(RuntimeError):
    """Slack ``apps.manifest.*`` (or ``tooling.tokens.rotate``) returned ok=False."""


_BOT_SCOPES = [
    "app_mentions:read",
    "channels:history",
    "channels:join",
    "channels:manage",
    "channels:read",
    "chat:write",
    "groups:history",
    "groups:read",
    "groups:write",
    "im:history",
    "im:read",
    "im:write",
    "mpim:history",
    "mpim:read",
    "reactions:read",
    "reactions:write",
    "usergroups:read",
    "users:read",
    "users:read.email",
]
_BOT_ONLY_SCOPES = frozenset(
    {
        "chat:write.customize",
        "chat:write.public",
    }
)
# Scopes for the human user's OAuth token (``xoxp-…``). ``SlackBotBackend``
# routes every outbound call (``chat.postMessage``, ``reactions.add`` /
# ``reactions.get``) through this token for Slack-Connect externally-shared
# channels — and for any channel whose Connect membership cannot be
# confirmed, where writes/reactions fail toward the user xoxp while reads
# fail safe to the bot (see ``SlackBotBackend._channel_token``) —
# because those channels reject the bot token with
# ``mcp_externally_shared_channel_restricted`` — hence ``chat:write``
# (posting) plus ``reactions:read`` / ``reactions:write``.
# ``build_manifest`` must declare a ``user`` scopes section or a reinstall
# never re-prompts for these grants and the xoxp token keeps whatever Slack
# defaulted (empirically: no reaction scopes).
# A manifest reinstall re-prompts OAuth consent for *exactly* this set and
# drops any user scope not listed, so the set must be a SUPERSET that keeps
# the capability the xoxp token is already relied on for: ``chat:write``
# (posting into Slack-Connect channels under the user's identity) and
# ``users:read`` (handle/id resolution). Listing only the two reaction
# scopes would silently revoke those on reinstall.
_USER_SCOPES = [
    "canvases:read",
    "canvases:write",
    "channels:history",
    "channels:read",
    "chat:write",
    "files:read",
    "groups:history",
    "groups:read",
    "groups:write.invites",
    "im:history",
    "im:read",
    "mpim:history",
    "mpim:read",
    "reactions:read",
    "reactions:write",
    "search:read",
    "search:read.files",
    "search:read.im",
    "search:read.mpim",
    "search:read.private",
    "search:read.public",
    "search:read.users",
    "users:read",
    "users:read.email",
]
_BOT_EVENTS = sorted(REQUIRED_SOCKET_EVENTS)

# ``dm_only`` scope profile (e.g. ``t3-teatree``): a bot that exists solely to
# talk to its one owner's DM — the DM post/read/react scopes, plus ``channels:manage``,
# the only scope Slack accepts for a bot to leave a public channel. NO other channel,
# group, or mpim scope, NO ``app_mentions:read``, and NO ``user`` (xoxp) section.
# The ``SlackBotBackend`` built with ``owner_dm_only=True`` enforces the same restriction in-process.
_DM_ONLY_BOT_SCOPES = [
    "channels:manage",
    "chat:write",
    "im:history",
    "im:read",
    "im:write",
    "reactions:read",
    "reactions:write",
    "users:read",
]
_DM_ONLY_BOT_EVENTS = sorted(DM_ONLY_SOCKET_EVENTS)


def _user_scopes_carry_no_bot_only_scope() -> None:
    leaked = _BOT_ONLY_SCOPES.intersection(_USER_SCOPES)
    if leaked:
        joined = ", ".join(sorted(leaked))
        message = f"_USER_SCOPES contains bot-only scope(s) Slack rejects on a user token: {joined}"
        raise AssertionError(message)


_user_scopes_carry_no_bot_only_scope()


def build_manifest(
    *, overlay_name: str, display_name: str = "", scope_profile: str = "full", redirect_urls: tuple[str, ...] = ()
) -> SlackManifest:
    """Build the Slack app manifest payload for *overlay_name*.

    The returned dict matches Slack's app-manifest schema. Display name
    defaults to ``factory`` when not overridden.

    *scope_profile* selects the OAuth scope set. ``"full"`` (default) is the
    read/write-everywhere bot plus the shared ``user`` (xoxp) scopes. ``"dm_only"``
    narrows the bot to its owner's 1:1 DM (:data:`_DM_ONLY_BOT_SCOPES`) and emits
    NO ``user`` scope section — a reinstall then grants only DM capability and
    revokes any channel/user scope the app previously held. An unknown profile
    fails LOUD. *redirect_urls* are the OAuth callbacks a person's connect returns to, on the full profile only.
    """
    name = display_name or "factory"
    if scope_profile not in {"full", "dm_only"}:
        msg = f"Unknown slack scope_profile: {scope_profile!r} (expected 'full' or 'dm_only')."
        raise ValueError(msg)
    if scope_profile == "dm_only":
        scopes: dict[str, list[str]] = {"bot": _DM_ONLY_BOT_SCOPES}
        bot_events = _DM_ONLY_BOT_EVENTS
    else:
        scopes = {"bot": _BOT_SCOPES, "user": _USER_SCOPES}
        bot_events = _BOT_EVENTS
    oauth_config: dict[str, Any] = {"scopes": scopes}
    if redirect_urls and scope_profile == "full":
        oauth_config["redirect_urls"] = list(redirect_urls)
    return {
        "display_information": {
            "name": name,
            "description": f"Teatree agent bot for the {overlay_name} overlay.",
        },
        "features": {
            "app_home": {
                "home_tab_enabled": False,
                "messages_tab_enabled": True,
                "messages_tab_read_only_enabled": False,
            },
            "bot_user": {"display_name": name, "always_online": True},
        },
        "oauth_config": oauth_config,
        "settings": {
            "event_subscriptions": {"bot_events": bot_events},
            "interactivity": {"is_enabled": True},
            "org_deploy_enabled": False,
            "socket_mode_enabled": True,
            "token_rotation_enabled": False,
        },
    }


_SLACK_CREATE_APP_URL = "https://api.slack.com/apps?new_app=1&manifest_json="


def manifest_install_url(manifest: SlackManifest) -> str:
    """Return the Slack ``api.slack.com/apps`` URL pre-filled with *manifest*.

    Slack may ignore the ``manifest_json`` query parameter depending on
    the workspace auth state. :func:`~teatree.cli.slack.setup.slack_bot_setup`
    prints the manifest JSON as a fallback so the user can always paste it
    manually.
    """
    encoded = urllib.parse.quote(json.dumps(manifest, separators=(",", ":")))
    return f"{_SLACK_CREATE_APP_URL}{encoded}"


def _slack_app_api(method: str, payload: dict[str, Any], *, token: str = "") -> dict[str, Any]:
    """POST to ``https://slack.com/api/<method>``, bearing *token* when one is given.

    An empty *token* omits the ``Authorization`` header entirely rather than
    sending ``Bearer `` — ``tooling.tokens.rotate`` takes no bearer credential
    (its refresh token is a form argument), and Slack rejects the call outright
    when one is presented.
    """
    headers = bearer_headers(token) if token else {}
    response = httpx.post(
        f"{SLACK_API_URL}/{method}",
        headers=headers,
        data=payload,
        timeout=30,
    )
    response.raise_for_status()
    return dict(response.json())


def export_manifest(*, app_id: str, config_token: str) -> SlackManifest:
    """Return the Slack app's current manifest via ``apps.manifest.export``."""
    result = _slack_app_api("apps.manifest.export", {"app_id": app_id}, token=config_token)
    if not result.get("ok"):
        raise SlackManifestError(str(result.get("error", "unknown error")))
    return dict(result["manifest"])


def update_manifest(*, app_id: str, manifest: SlackManifest, config_token: str) -> dict[str, Any]:
    """Apply *manifest* to the app in place via ``apps.manifest.update``."""
    result = _slack_app_api(
        "apps.manifest.update",
        {"app_id": app_id, "manifest": json.dumps(manifest)},
        token=config_token,
    )
    if not result.get("ok"):
        raise SlackManifestError(str(result.get("error", "unknown error")))
    return result


def rotate_config_token(*, refresh_token: str) -> tuple[str, str]:
    """Rotate the app-config token pair via ``tooling.tokens.rotate``.

    Slack documents this method as requiring NO authentication: the refresh
    token is the ``refresh_token`` ARGUMENT, not a bearer credential. Sending it
    in an ``Authorization`` header — as this did — makes Slack reject the call
    with ``invalid_auth`` before it ever reads the argument, so rotation failed
    no matter how fresh the stored pair was. That is why the reactive
    rotate-on-``invalid_auth`` path could never actually recover a pair.

    Returns ``(access_token, refresh_token)``.
    """
    result = _slack_app_api("tooling.tokens.rotate", {"refresh_token": refresh_token})
    if not result.get("ok"):
        raise SlackManifestError(str(result.get("error", "unknown error")))
    return str(result["token"]), str(result["refresh_token"])


def _scope_set(manifest: SlackManifest, kind: str) -> set[str]:
    return set(manifest.get("oauth_config", {}).get("scopes", {}).get(kind, []))


def _live_redirect_urls(manifest: SlackManifest) -> tuple[str, ...]:
    return tuple(manifest.get("oauth_config", {}).get("redirect_urls", []))


def updated_manifest(current: SlackManifest, *, overlay_name: str, scope_profile: str) -> SlackManifest:
    """The manifest an installed app is updated to: the shipped one, keeping its name and OAuth callbacks."""
    return build_manifest(
        overlay_name=overlay_name,
        display_name=str(current.get("display_information", {}).get("name") or ""),
        scope_profile=scope_profile,
        redirect_urls=_live_redirect_urls(current),
    )


def manifests_equivalent(a: SlackManifest, b: SlackManifest) -> bool:
    """Compare only the teatree-owned manifest fields, order-insensitively."""

    def shape(m: SlackManifest) -> tuple[Any, ...]:
        settings = m.get("settings", {})
        return (
            _scope_set(m, "bot"),
            _scope_set(m, "user"),
            frozenset(_live_redirect_urls(m)),
            frozenset(settings.get("event_subscriptions", {}).get("bot_events", [])),
            settings.get("socket_mode_enabled"),
            settings.get("interactivity", {}).get("is_enabled"),
            m.get("display_information", {}).get("name"),
        )

    return shape(a) == shape(b)


__all__ = [
    "_BOT_ONLY_SCOPES",
    "_CONFIG_REFRESH_REF",
    "_CONFIG_TOKEN_REF",
    "_USER_SCOPES",
    "SlackManifest",
    "SlackManifestError",
    "_slack_app_api",
    "_user_scopes_carry_no_bot_only_scope",
    "build_manifest",
    "export_manifest",
    "manifest_install_url",
    "manifests_equivalent",
    "rotate_config_token",
    "update_manifest",
    "updated_manifest",
]
