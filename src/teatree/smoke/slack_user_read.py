"""Read one named message with the admin's user token, for the smoke run: its author, time and length, never its text.

It uses the one reader the factory has for the user token (:mod:`teatree.core.slack_read`), which admits nothing but
reads, and never the bot token, which sees only the conversations it was added to. The worker runs it, because a slot
holds no user token.
"""

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.slack_read import (
    ReadWindow,
    SlackReadError,
    SlackTarget,
    parse_target,
    read_messages,
    read_only_getter,
)
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.registry import how_to_set_in_factory_entry
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED, ProbeResult
from teatree.types import RawAPIDict

SET_THE_MESSAGE = how_to_set_in_factory_entry("smoke_slack_user_read_message", "<permalink of one message>")
FIX_NO_USER_AUTH = "run t3 setup slack-user-token on the worker and store the admin's user token"


def _target(permalink: str) -> SlackTarget | ProbeResult:
    if not permalink:
        return ProbeResult(BLOCKED, "no message named, so nothing was read", SET_THE_MESSAGE)
    try:
        target = parse_target(permalink)
    except ValueError as exc:
        return ProbeResult(BLOCKED, f"the named message is not a message link: {exc}", SET_THE_MESSAGE)
    return target if target.ts else ProbeResult(BLOCKED, "the named link names no message", SET_THE_MESSAGE)


def read_named_message(permalink: str) -> ProbeResult:
    target = _target(permalink)
    if isinstance(target, ProbeResult):
        return target
    backend = messaging_from_overlay(FACTORY_OVERLAY)
    user_token = str(getattr(backend, "user_token", "") or "")
    get = getattr(backend, "get", None)
    if not user_token or not callable(get):
        return ProbeResult(BLOCKED, "no user token is configured on this host, so nothing was read", FIX_NO_USER_AUTH)

    def with_the_user_token(method: str, params: dict[str, str | int]) -> RawAPIDict:
        return get(method, params, token=user_token)

    try:
        rows = read_messages(read_only_getter(with_the_user_token), target, ReadWindow(limit=1))
    except SlackReadError as exc:
        return _refused(exc)
    named = next((index for index, row in enumerate(rows) if row.ts == target.ts), None)
    if named is None:
        return ProbeResult(
            FAILED, "the message was not found in the channel", "check the named link and that the admin can read it"
        )
    replies = sum(1 for row in rows[named + 1 :] if row.depth > rows[named].depth)
    message = rows[named]
    return ProbeResult(
        WORKED, f"author {message.user}, ts {message.ts}, {len(message.text)} characters, {replies} replies"
    )


def _refused(refusal: SlackReadError) -> ProbeResult:
    if refusal.error == "missing_scope":
        scope = refusal.needed or "the scope the read names"
        return ProbeResult(
            FAILED,
            f"{refusal.method} failed: missing_scope (needed scope: {scope})",
            f"add the scope {scope} to the user token's app and re-authorise",
        )
    return ProbeResult(
        FAILED,
        f"{refusal.method} failed: {refusal.error}",
        "check the named link, that the admin can read the channel, and that the user token is valid",
    )
