from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from teatree.loop.slack_answer.in_flight import react_in_flight
from teatree.loop.slack_answer.vocabulary import InboundReaction
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.slack_answer.coalescing import _Unit


class _Backend:
    def __init__(self, answer: RawAPIDict) -> None:
        self.answer = answer
        self.reactions: list[tuple[str, str, str]] = []

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return self.answer


_UNIT = cast("_Unit", SimpleNamespace(channel="D1", slack_ts="1.0"))


@pytest.mark.parametrize("answer", [{"ok": True}, {"ok": False, "error": "already_reacted"}])
def test_a_confirmed_or_repeated_reaction_is_accepted(answer: RawAPIDict) -> None:
    backend = _Backend(answer)

    react_in_flight(cast("MessagingBackend", backend), _UNIT)

    assert backend.reactions == [("D1", "1.0", InboundReaction.IN_FLIGHT)]


def test_a_reaction_slack_did_not_confirm_raises() -> None:
    with pytest.raises(RuntimeError, match="not confirmed"):
        react_in_flight(cast("MessagingBackend", _Backend({"ok": False, "error": "ratelimited"})), _UNIT)
