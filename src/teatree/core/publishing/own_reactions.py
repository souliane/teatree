"""The account the factory's own reactions take, and what a backend answers to tell them apart and take them back."""

from typing import Protocol, runtime_checkable

from teatree.types import RawAPIDict


@runtime_checkable
class OwnReactionBackend(Protocol):
    """What only the Slack backend can do: name the account its own reactions take, tell them apart, take them back."""

    def own_reactions_as_bot(self, channel: str) -> bool: ...  # pragma: no branch

    def reacted_message(self, *, channel: str, ts: str) -> RawAPIDict: ...  # pragma: no branch

    def has_own_reaction(self, message: RawAPIDict, emoji: str) -> bool: ...  # pragma: no branch

    def remove_own_reaction_routed(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict: ...  # pragma: no branch


def reacts_as_bot(messaging: object, channel: str) -> bool:
    """Whether the factory's own reaction on *channel* is its bot's; a backend that cannot say keeps the bot."""
    return not isinstance(messaging, OwnReactionBackend) or bool(messaging.own_reactions_as_bot(channel))


__all__ = ["OwnReactionBackend", "reacts_as_bot"]
