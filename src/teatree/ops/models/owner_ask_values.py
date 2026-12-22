"""The values an owner ask is raised and evidenced with."""

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypedDict

from teatree.core.models import Ticket


@dataclass(frozen=True, slots=True)
class Evidence:
    ref_kind: str = ""
    ref: str = ""
    observed: str = ""


NO_EVIDENCE = Evidence()


def agent_reference(agent_id: str) -> str:
    return f"agent:{agent_id}"


class ReadFact(TypedDict):
    kind: str
    ref: str
    observed: str


class RestateFacts(TypedDict):
    """What a finished restate read, kept on its dispatch row: the ask's own facts and each reference read back."""

    ledger: list[str]
    read: list[ReadFact]
    delivered: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class Obligation:
    """What a peer, scanner or duty owes: who raised it, what and why, and when or on which check it is read."""

    origin: str
    requester: str
    key: str
    what: str
    why: str = ""
    due: dt.date | None = None
    condition: str = ""
    condition_args: Mapping[str, object] = field(default_factory=dict)
    role: str = ""
    ticket: Ticket | None = None
