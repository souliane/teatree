from collections.abc import Callable
from contextlib import ExitStack
from unittest.mock import patch

from teatree.backends.slack.web_reads import resolve_unique_active_user_id
from teatree.types import RawAPIDict

BOT_ID = "U_BOT"
BOT_BOT_ID = "B_BOT"
BOT_AUTH: RawAPIDict = {"ok": True, "user_id": BOT_ID, "bot_id": BOT_BOT_ID}


def slack_member(member_id: str, name: str, **fields: object) -> RawAPIDict:
    """An active, full workspace member unless *fields* say otherwise."""
    flags = {"deleted": False, "is_bot": False, "is_restricted": False, "is_ultra_restricted": False}
    return {"id": member_id, "name": name, "real_name": "", "profile": {"display_name": ""}, **flags, **fields}


def resolve_in(members: Callable[[], list[RawAPIDict]], handle: str) -> str:
    """The workspace directory lookup the core review rule uses, served from *members*."""
    listing = {"ok": True, "members": members(), "response_metadata": {"next_cursor": ""}}
    return resolve_unique_active_user_id(get=lambda _method, _params: listing, handle=handle)


def owner_is(slack_id: str) -> ExitStack:
    """Pin the owner's Slack id for the overlay's own-identity read and the core engagement rule."""
    stack = ExitStack()
    for target in (
        "teatree.colleague_review.review_ping.resolve_user_id",
        "teatree.core.review.review_channel.resolve_user_id",
    ):
        stack.enter_context(patch(target, return_value=slack_id))
    return stack
