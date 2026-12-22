"""Who holds an emoji on a Slack message: the one home of every "already reacted" decision.

"Already reacted" is always asked of an identity — the user id whose token placed the
reaction — never of the message as a whole: a colleague's ``:eyes:`` is theirs, not the
factory's. ``tests/quality/test_reaction_presence_single_home.py`` fails on a second copy.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from teatree.types import RawAPIDict


def reactors(message: "RawAPIDict | None", emoji: str) -> frozenset[str]:
    """The user ids that hold *emoji* on *message*; empty for a missing or malformed ``reactions`` block."""
    reactions = (message or {}).get("reactions")
    if not isinstance(reactions, list):
        return frozenset()
    held: set[str] = set()
    for raw in reactions:
        if not isinstance(raw, dict):
            continue
        reaction = cast("RawAPIDict", raw)
        users = reaction.get("users")
        if reaction.get("name") == emoji and isinstance(users, list):
            held.update(user for user in users if isinstance(user, str) and user)
    return frozenset(held)


def reacted_by(message: "RawAPIDict | None", emoji: str, user_ids: Iterable[str]) -> bool:
    """True when one of *user_ids* holds *emoji* on *message*; another reactor's identical emoji never counts."""
    return not reactors(message, emoji).isdisjoint(user_id for user_id in user_ids if user_id)


__all__ = ["reacted_by", "reactors"]
