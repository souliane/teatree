"""The in-flight reaction a dispatched or steered message carries, confirmed by Slack or raised."""

import re
from typing import TYPE_CHECKING

from teatree.backends.slack.react_errors import SlackReactionError
from teatree.loop.slack_answer.vocabulary import InboundReaction

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.slack_answer.coalescing import _Unit


def react_in_flight(backend: "MessagingBackend", unit: "_Unit") -> None:
    reaction = backend.react(channel=unit.channel, ts=unit.slack_ts, emoji=InboundReaction.IN_FLIGHT)
    error = reaction.get("error")
    if reaction.get("ok") is not True and error != "already_reacted":
        code = (
            error
            if isinstance(error, str) and re.fullmatch(r"(?:reactions_unreadable: )?[a-z][a-z0-9_]{0,63}", error)
            else "unknown_error"
        )
        raise SlackReactionError(code, f"in-flight reaction was not confirmed by Slack ({code})")
