"""Thin Slack REST helpers for the live merge-data path.

Split out of ``gitlab_client`` so the module name names the API it talks to.
Same contract as its GitLab sibling: every call accepts an optional
``httpx.Client`` so tests inject an ``httpx.MockTransport`` and no live
network or live host is ever touched, and the token is the overlay admin's own,
read through the same credentials home the overlay config uses, wrapped in a
module-level seam the tests can exercise. This leaf reads secrets directly,
never reaching up to the ``DefaultOverlay`` top.
"""

from collections.abc import Callable

import httpx

from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.secret_store.secret_registry import SLACK_USER_TOKENS
from teatree.slack_bot._http import client_or_default
from teatree.user_secrets.slack_user_token import owner_slack_id, owner_slack_user_token

type SlackGet = Callable[[str, dict[str, str | int]], dict]


class SlackAccountMissingError(RuntimeError):
    def __init__(self, method: str) -> None:
        super().__init__(
            f"Slack {method} was not called: the admin the overlay serves has no {SLACK_USER_TOKENS.label} stored"
        )


def _slack_token() -> str:
    return owner_slack_user_token(owner_slack_id())


def _user_token(method: str) -> str:
    if token := _slack_token():
        return token
    raise SlackAccountMissingError(method)


def read_slack_thread(channel: str, thread_ts: str, *, client: httpx.Client | None = None) -> list[dict]:
    """Return the messages of a Slack thread via ``conversations.replies``.

    ``channel`` may be a ``#name`` or bare name; Slack's API resolves the
    channel id server-side from the name when the token has the right
    scopes, so the ``#`` is stripped and the name passed through.
    """
    cli, owns = client_or_default(client)
    try:
        response = cli.get(
            f"{SLACK_API_URL}/conversations.replies",
            params={"channel": channel.lstrip("#"), "ts": thread_ts},
            headers=bearer_headers(_user_token("conversations.replies")),
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok", False):
            msg = f"Slack conversations.replies failed: {payload.get('error', 'unknown error')}"
            raise RuntimeError(msg)
        return list(payload.get("messages", []))
    finally:
        if owns:
            cli.close()


def get_channel_name(channel_id: str, *, client: httpx.Client | None = None) -> str:
    """Resolve a Slack channel ID (``Cxxxx``/``Gxxxx``) to its name.

    The live Slack webhook persists ``event["channel"]`` — a channel **ID**,
    not a name (``slack_webhook.py``). The partner-channel auto-merge guard
    compares against channel **names**, so the ID must be resolved before the
    comparison or the guard silently never fires.

    Returns the bare channel name (no leading ``#``).

    Raises:
        RuntimeError: when Slack ``conversations.info`` reports an error.
    """
    cli, owns = client_or_default(client)
    try:
        response = cli.get(
            f"{SLACK_API_URL}/conversations.info",
            params={"channel": channel_id},
            headers=bearer_headers(_user_token("conversations.info")),
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok", False):
            msg = f"Slack conversations.info failed: {payload.get('error', 'unknown error')}"
            raise RuntimeError(msg)
        return str(payload.get("channel", {}).get("name", "")).lstrip("#")
    finally:
        if owns:
            cli.close()
