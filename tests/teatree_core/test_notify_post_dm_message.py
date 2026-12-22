"""The one wire call of an owner DM: the text-only post stays a three-argument call, a table adds only ``blocks``."""

from dataclasses import dataclass, field
from typing import cast

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.notify import post_dm_message
from teatree.types import RawAPIDict


@dataclass
class _Backend:
    calls: list[dict[str, object]] = field(default_factory=list)

    def post_message(self, **kwargs: object) -> RawAPIDict:
        self.calls.append(kwargs)
        return {"ok": True, "ts": "1.1"}


def _messaging(backend: _Backend) -> MessagingBackend:
    return cast("MessagingBackend", backend)


def test_a_text_only_post_passes_exactly_the_channel_the_text_and_the_thread() -> None:
    backend = _Backend()

    response = post_dm_message(_messaging(backend), channel="D1", text="hello", thread_ts="9.9")

    assert response == {"ok": True, "ts": "1.1"}
    assert backend.calls == [{"channel": "D1", "text": "hello", "thread_ts": "9.9"}]


def test_a_post_with_a_table_adds_the_blocks_and_nothing_else() -> None:
    backend = _Backend()
    blocks: list[RawAPIDict] = [{"type": "section"}]

    post_dm_message(_messaging(backend), channel="D1", text="hello", thread_ts="", blocks=blocks)

    assert backend.calls == [{"channel": "D1", "text": "hello", "thread_ts": "", "blocks": blocks}]
