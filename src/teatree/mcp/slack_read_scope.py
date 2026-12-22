"""Which Slack conversations a caller may read with the bot's token: the channels the bot is in, and their own DM."""

from collections.abc import Callable

from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.notify_targets import resolve_user_id
from teatree.mcp.access import LOCAL_SOURCE, Caller
from teatree.types import AskerLevel, RawAPIDict

type ChannelInfo = Callable[[str], RawAPIDict]


def reader_slack_id(caller: Caller) -> str:
    """The Slack user whose direct message with the bot *caller* may read: a run reads its requester's."""
    if caller.own is not None:
        return OperatorIdentity.objects.slack_handle_of_task_requester(caller.own.task_id)
    if caller.source == LOCAL_SOURCE and caller.role is AskerLevel.ADMIN:
        return resolve_user_id()
    return OperatorIdentity.objects.slack_handle_of(caller.key) if caller.key else ""


def _conversation(channel: str, channel_info: ChannelInfo | None) -> RawAPIDict | str:
    if channel_info is None or not channel:
        return "what it is cannot be checked"
    answer = channel_info(channel)
    info = answer.get("channel") if answer.get("ok") else None
    if not isinstance(info, dict) or info.get("id") != channel:
        return f"Slack did not say what it is ({answer.get('error', '')})"
    return info


def _kind_refusal(caller: Caller, info: RawAPIDict) -> str:
    if info.get("is_mpim") is True:
        return "it is a group direct message"
    if info.get("is_im") is True:
        reader = reader_slack_id(caller)
        return (
            "" if reader and info.get("user") == reader else "it is a direct message between the bot and someone else"
        )
    return "" if info.get("is_member") is True else "the bot is not a member of it"


def read_refusal(caller: Caller, channel: str, channel_info: ChannelInfo | None) -> str:
    """Why *caller* may not read *channel* with the bot's token; empty when they may."""
    info = _conversation(channel, channel_info)
    why = info if isinstance(info, str) else _kind_refusal(caller, info)
    return f"Slack conversation {channel or '(none given)'} is not read: {why}." if why else ""
