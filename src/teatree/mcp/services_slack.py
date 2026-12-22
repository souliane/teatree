"""Slack MCP tool group — reads, one gated reaction write, and the undo of what the factory bot put there.

Registered only when a registered overlay declares ``Service.SLACK``. The
messaging client is resolved through
:func:`teatree.core.backend_factory.configured_messaging_from_overlay` (a core
seam that returns ``None`` for a noop-messaging declarer so the resolver reaches
the credentialed overlay), never a direct ``teatree.backends.slack``
import, so the transport-boundary fitness test holds. The reads stay read-only; the reaction write (``slack_react``)
routes through :class:`~teatree.core.on_behalf_egress.OnBehalfSlackEgress` — the single
colleague-surface Slack egress owner — so the send-proxy, the on-behalf
approval gate, and the after-post notify receipt all fire (a self-DM reaction is
ungated by design; a colleague-surface reaction with no recorded approval is
refused). The undo writes (``slack_unreact``, ``slack_edit``, ``slack_delete``) run the ``t3 <overlay> post`` checks
through :class:`~teatree.core.publishing.own_message_egress.OwnMessageEgress`: Slack must show the bot placed or
wrote it. All other posting stays on the gated ``t3`` / review surfaces.
"""

from collections.abc import Callable
from typing import Any

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.publishing.own_message_egress import (
    OwnMessageChange,
    OwnMessageEgress,
    OwnMessageRefusedError,
    OwnMessageRequest,
)
from teatree.core.send_proxy import SendBlockedError
from teatree.mcp.access import current_caller
from teatree.mcp.service_resolver import SLACK
from teatree.mcp.slack_read_scope import read_refusal
from teatree.types import ChannelReadRefusedError, ScannerError

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
_UNDO = ToolAnnotations(read_only_hint=False, destructive_hint=True)


def _client() -> MessagingBackend:
    return SLACK.resolve()


def _channel_info(client: MessagingBackend) -> Callable[[str], dict[str, Any]] | None:
    get = getattr(client, "get", None)
    return None if not callable(get) else lambda channel: get("conversations.info", {"channel": channel})


def _readable(client: MessagingBackend, channel: str) -> MessagingBackend:
    if why := read_refusal(current_caller(), channel, _channel_info(client)):
        raise ToolError(why)
    return client


class MentionQueueUnreadableError(ToolError):
    """``slack_mentions`` found no queue to read — never "the user was not mentioned".

    A ``ToolError`` keeps this refusal's full text on the way out of ``call_tool``;
    an unexpected crash instead carries a redacted, capped reason.
    """

    def __init__(self) -> None:
        super().__init__(
            "Cannot read mentions: this process holds no Socket-Mode mention queue. The receiver "
            "(`t3 slack listen`) writes inbound mentions to slack-events.jsonl, which the loop's "
            "SlackMentionsScanner drains in its own process — an MCP server started separately "
            "sees an empty in-memory queue whether or not the user was mentioned. Read the "
            "action_needed statusline zone, or the drained mention signals, instead."
        )


async def _slack_mentions(*, since: str = "") -> list[dict[str, Any]]:
    """Queued Socket-Mode mentions — refuses loudly rather than returning a misleading ``[]``.

    An agent asking "was I pinged?" cannot act on a bare empty list: "nobody
    mentioned you" and "this process cannot see mentions at all" are opposite
    facts, and only the second is ever true here — the queue is filled in the
    receiver's process, not the MCP server's. Same hardening as the sibling
    ``slack_channel_history``, whose silent-empty form reported the first while
    meaning the second.
    """

    def _mentions() -> list[dict[str, Any]]:
        client = _client()
        caller, info = current_caller(), _channel_info(client)
        return [
            m for m in client.fetch_mentions(since=since) if not read_refusal(caller, str(m.get("channel") or ""), info)
        ]

    mentions = await sync_to_async(_mentions, thread_sensitive=True)()
    if not mentions:
        raise MentionQueueUnreadableError
    return mentions


async def _slack_channel_history(channel: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """Recent messages in *channel* — refuses loudly rather than returning a misleading ``[]``.

    An agent asking about ONE channel cannot act on a bare empty list: "the channel
    is quiet" and "the selected token cannot read it" are opposite facts.
    When both tokens are configured, non-DMs use the user token and DMs retry a bot
    membership refusal as the user; bot-only reads use the bot, and user-only reads
    use the user. ``[]`` means genuinely empty. Backend refusals become ``ToolError``
    here so the full refusal text survives ``call_tool``.
    """
    try:
        return await sync_to_async(
            lambda: _readable(_client(), channel).fetch_channel_history_or_refuse(channel=channel, limit=limit),
            thread_sensitive=True,
        )()
    except ChannelReadRefusedError as refused:
        prior = refused.__context__
        reason = str(refused)
        if isinstance(prior, ChannelReadRefusedError) and prior.channel == refused.channel:
            reason = f"{reason} Bot read: {prior.error_code}; user retry: {refused.error_code}."
        raise ToolError(reason) from refused
    except ScannerError as refused:
        raise ToolError(str(refused)) from refused


async def _slack_thread_replies(channel: str, thread_ts: str) -> list[dict[str, Any]]:
    """Every message in one thread; errors with Slack's error code (never returns an empty list) when refused.

    "Nobody replied" and "this token may not read that channel" are opposite facts; the backend
    retries a bot ``not_in_channel`` through the user token when configured and raises what is
    left, so ``[]`` means genuinely empty.
    """
    if not channel or not thread_ts:
        msg = "slack_thread_replies needs a non-empty channel and thread_ts; Slack was not asked."
        raise ToolError(msg)
    return await sync_to_async(
        lambda: _readable(_client(), channel).fetch_thread_replies(channel=channel, thread_ts=thread_ts),
        thread_sensitive=True,
    )()


async def _slack_permalink(channel: str, ts: str) -> str:
    """The permalink for one message."""
    return await sync_to_async(
        lambda: _readable(_client(), channel).get_permalink(channel=channel, ts=ts), thread_sensitive=True
    )()


async def _slack_react(channel: str, ts: str, emoji: str) -> dict[str, Any]:
    """Add an emoji reaction, gated on a colleague surface, ungated for a self-DM.

    Routes through :class:`OnBehalfSlackEgress` so a colleague/channel reaction
    runs the send-proxy + the on-behalf approval gate + the after-post
    notify receipt; a self-DM (the user's own DM) is ungated. A blocked
    colleague reaction returns ``ok=false`` and a ``blocked`` remediation string
    instead of crashing the tool call.
    """

    def _react() -> dict[str, Any]:
        name = emoji.strip().strip(":")
        try:
            response = OnBehalfSlackEgress(_client()).react(
                channel=channel,
                ts=ts,
                emoji=name,
                target=channel,
                action="mcp_slack_react",
                destination=channel,
            )
        except OnBehalfPostBlockedError as blocked:
            return {"ok": False, "blocked": str(blocked)}
        return {"ok": bool(response.get("ok")), "channel": channel, "ts": ts, "response": response}

    return await sync_to_async(_react, thread_sensitive=True)()


def _undo(change: Callable[[OwnMessageEgress], dict[str, Any]]) -> dict[str, Any]:
    try:
        return change(OwnMessageEgress(_client()))
    except OwnMessageRefusedError as refused:
        return {"ok": False, "refused": str(refused)}
    except (OnBehalfPostBlockedError, SendBlockedError) as blocked:
        return {"ok": False, "blocked": str(blocked)}


def _changed(change: OwnMessageChange | None) -> dict[str, Any]:
    if change is None:
        return {"ok": False, "refused": "Slack says the message is gone, so nothing was changed"}
    return {"ok": bool(change.response.get("ok")), "message": change.message.preview, "response": change.response}


async def _slack_unreact(channel: str, ts: str, emoji: str) -> dict[str, Any]:
    """Take back a reaction the factory placed; a reaction Slack shows is anyone else's is refused, untouched."""

    def _remove(egress: OwnMessageEgress) -> dict[str, Any]:
        removed = egress.remove_own_reaction(
            channel=channel, ts=ts, emoji=emoji, target=channel, action="mcp_slack_unreact"
        )
        return {"ok": True, "removed": removed.preview}

    return await sync_to_async(lambda: _undo(_remove), thread_sensitive=True)()


async def _slack_edit(channel: str, ts: str, text: str, thread_ts: str = "") -> dict[str, Any]:
    """Replace the text of a message the factory bot posted; the old text is kept in the audit ledger first."""
    request = OwnMessageRequest(channel, ts, channel, "mcp_slack_edit", thread_ts, new_text=text)
    return await sync_to_async(
        lambda: _undo(lambda egress: _changed(egress.change_own(request))), thread_sensitive=True
    )()


async def _slack_delete(channel: str, ts: str, thread_ts: str = "") -> dict[str, Any]:
    """Delete a message the factory bot posted, never a thread parent people replied to; the text is kept first."""
    request = OwnMessageRequest(channel, ts, channel, "mcp_slack_delete", thread_ts)
    return await sync_to_async(
        lambda: _undo(lambda egress: _changed(egress.change_own(request))), thread_sensitive=True
    )()


def register(server: MCPServer) -> None:
    server.add_tool(_slack_mentions, name="slack_mentions", annotations=_READ_ONLY)
    server.add_tool(_slack_channel_history, name="slack_channel_history", annotations=_READ_ONLY)
    server.add_tool(_slack_thread_replies, name="slack_thread_replies", annotations=_READ_ONLY)
    server.add_tool(_slack_permalink, name="slack_permalink", annotations=_READ_ONLY)
    server.add_tool(_slack_react, name="slack_react", annotations=_WRITE)
    server.add_tool(_slack_unreact, name="slack_unreact", annotations=_UNDO)
    server.add_tool(_slack_edit, name="slack_edit", annotations=_UNDO)
    server.add_tool(_slack_delete, name="slack_delete", annotations=_UNDO)
