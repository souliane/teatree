"""The words the owner-ask ledger is written in: its kinds, states and the edges between them."""

import datetime as dt
from itertools import pairwise

from django.db import models

DELIVERY_READBACK = "owner_ask_delivery_readback"
COORDINATOR_WATCH_REQUESTER = "coordinator watch"
FAILED_TASK_DUTY_PREFIX = "watch:failed-task:"
WATCH_DUTY_PREFIX = "coordinator-watch:"
ORDERED_OFF_PREFIX = "watch:loop-ordered-off:"
HELD_OFF_PREFIX = "watch:loop-held-off:"
_ORDER_STAMP = "%Y%m%dT%H%M%S%fZ"
_NO_TIME = "untimed"


def watch_duty_key(overlay: str) -> str:
    return f"{WATCH_DUTY_PREFIX}{overlay}"


def ordered_off_key(loop: str, set_at: dt.datetime | None) -> str:
    stamp = _NO_TIME if set_at is None else f"{set_at.astimezone(dt.UTC):{_ORDER_STAMP}}"
    return f"{ORDERED_OFF_PREFIX}{loop}:{stamp}"


def ordered_off(key: str) -> tuple[str, dt.datetime | None] | None:
    """The loop and the exact order a finding keyed by :func:`ordered_off_key` is about; an untimed one is ``None``."""
    loop, _, stamp = key.removeprefix(ORDERED_OFF_PREFIX).rpartition(":")
    if not key.startswith(ORDERED_OFF_PREFIX) or not loop:
        return None
    if stamp == _NO_TIME:
        return loop, None
    try:
        return loop, dt.datetime.strptime(stamp, _ORDER_STAMP).replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def order_named(set_at: dt.datetime | None) -> str:
    """An owner's order as a card names it: by its day, when the time it was given is recorded."""
    return "order" if set_at is None else f"order of {set_at:%d %b}"


class AskSource(models.TextChoices):
    SLACK_DM = "slack_dm"
    MAC_TRANSCRIPT = "mac_transcript"
    IMPORT = "import"
    CLI = "cli"
    OBLIGATION = "obligation"


class AskOrigin(models.TextChoices):
    OWNER = "owner"
    PEER = "peer"
    SCANNER = "scanner"
    DUTY = "duty"


class AskState(models.TextChoices):
    ASKED = "asked"
    PLANNED = "planned"
    IN_FLIGHT = "in_flight"
    DELIVERED = "delivered"
    ACKNOWLEDGED = "acknowledged"
    WITHDRAWN = "withdrawn"


FORWARD = (AskState.ASKED, AskState.PLANNED, AskState.IN_FLIGHT, AskState.DELIVERED, AskState.ACKNOWLEDGED)
OPEN_STATES = FORWARD[:-1]
CLOSING_STATES = (AskState.ACKNOWLEDGED, AskState.WITHDRAWN)
EDGES = (*pairwise(FORWARD), *((state, AskState.WITHDRAWN) for state in OPEN_STATES))


def forward_steps(start: str, target: str) -> tuple[AskState, ...]:
    """The states an ask in *start* passes through, in order, to reach *target*."""
    return FORWARD[FORWARD.index(AskState(start)) + 1 : FORWARD.index(AskState(target)) + 1]


class VersionKind(models.TextChoices):
    ORIGINAL = "original"
    NARROW = "narrow"
    DEFER = "defer"
    REWORD = "reword"
    RESTATEMENT = "restatement"


class VersionStatus(models.TextChoices):
    IN_FORCE = "in_force"
    PROPOSED = "proposed"
    SUPERSEDED = "superseded"


class Actor(models.TextChoices):
    OWNER = "owner"
    AGENT = "agent"
    LOOP = "loop"
    RESTATE = "restate"


class EventKind(models.TextChoices):
    TRANSITION = "transition"
    EVIDENCE = "evidence"
    VERIFY_MISMATCH = "verify_mismatch"
    VERIFY_CLEARED = "verify_cleared"
    VERSION_PROPOSED = "version_proposed"
    VERSION_ACCEPTED = "version_accepted"
    VERSION_DECLINED = "version_declined"
    DISPATCHED = "dispatched"
    WORKER_LOST = "worker_lost"
    STALE = "stale"
    CHASED = "chased"
    NOT_APPLIED = "not_applied"
    FLAGGED = "flagged"
    WAIT_ACCEPTED = "wait_accepted"
    STALLED = "stalled"
    THREAD_UNREADABLE = "thread_unreadable"
    ALSO_RAISED = "also_raised"
    CONDITION_READ = "condition_read"


class RefKind(models.TextChoices):
    FORGE_MR = "forge_mr"
    FILE = "file"
    SNIPPET = "snippet"
    TASK = "task"
    CARD = "card"
    OWNER_MESSAGE = "owner_message"
    GRANT = "grant"
    NOTE = "note"
    CONDITION = "condition"


READ_BACK_KINDS = (RefKind.FORGE_MR, RefKind.FILE, RefKind.SNIPPET)
CLOSING_EVIDENCE_KINDS = (*READ_BACK_KINDS, RefKind.CONDITION)
NOT_PROGRESS = (
    EventKind.VERIFY_MISMATCH,
    EventKind.VERIFY_CLEARED,
    EventKind.VERSION_PROPOSED,
    EventKind.DISPATCHED,
    EventKind.WORKER_LOST,
    EventKind.STALE,
    EventKind.CHASED,
    EventKind.NOT_APPLIED,
    EventKind.FLAGGED,
    EventKind.WAIT_ACCEPTED,
    EventKind.STALLED,
    EventKind.THREAD_UNREADABLE,
    EventKind.ALSO_RAISED,
    EventKind.CONDITION_READ,
)
#: What the loop logs about its own dispatching and chasing: none of it is a fact a restate reads.
DISPATCH_BOOKKEEPING = (
    EventKind.DISPATCHED,
    EventKind.WORKER_LOST,
    EventKind.STALE,
    EventKind.STALLED,
    EventKind.CHASED,
    EventKind.THREAD_UNREADABLE,
)
NEXT_STEP = {
    AskState.ASKED: "a worker plans it",
    AskState.PLANNED: "a worker starts it",
    AskState.IN_FLIGHT: "a worker delivers it, with a read-back of the artefact",
    AskState.DELIVERED: "the owner acknowledges the delivery",
}
OWNER_ASKED_STEP = "a worker restates it and the person confirms the reading"
OWNER_WORD_KINDS = (RefKind.CARD, RefKind.OWNER_MESSAGE, RefKind.GRANT)
RAISED_BY = {AskOrigin.PEER: Actor.AGENT, AskOrigin.SCANNER: Actor.LOOP, AskOrigin.DUTY: Actor.LOOP}
#: The origins of an obligation the factory's own loops raised: work on it is the factory's own repair.
RAISED_BY_A_LOOP = frozenset(origin for origin, actor in RAISED_BY.items() if actor == Actor.LOOP)
