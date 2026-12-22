"""A live task's identity, command fence and advertised facts."""

import uuid
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict

from teatree.generation import current_generation


class SessionFacts(TypedDict):
    task: int
    ticket: int | None
    phase: str
    harness: str
    model: str
    state: str
    steerable: bool
    pending_inputs: int
    elapsed_seconds: float
    tool_calls: int
    open_tool: str | None
    open_tool_seconds: float | None
    last_event_age_seconds: float | None
    context_tokens: int | None
    attempt: str
    generation: str


class PeerIdentity(TypedDict):
    address: str
    harness: str
    label: str
    ticket: NotRequired[str]
    room: NotRequired[str]
    phase: NotRequired[str]
    can_receive: NotRequired[bool]
    instance: NotRequired[str]


@dataclass(frozen=True, slots=True)
class LiveFence:
    attempt: str
    generation: str

    @classmethod
    def mint(cls) -> "LiveFence":
        return cls(uuid.uuid4().hex, current_generation())


@dataclass(frozen=True, slots=True)
class LiveTask:
    pk: int
    ticket: int | None
    phase: str
    harness: str
    model: str
    fence: LiveFence = field(default_factory=LiveFence.mint)
