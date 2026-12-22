"""The worker's live sessions as it last published them, and the age past which a published row is stale."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from teatree.core.admission.measured_admission import METRIC_MAX_AGE_SECONDS
from teatree.core.models import FactoryFigures

STALE_AFTER_SECONDS = METRIC_MAX_AGE_SECONDS


class PublishedSession(NamedTuple):
    task: int
    attempt: str
    phase: str
    model: str
    started_at: datetime


@dataclass(frozen=True, slots=True)
class LiveInventory:
    """The worker's live sessions as it last published them; ``unread`` names why the list is incomplete."""

    sessions: tuple[PublishedSession, ...] = ()
    unread: str = ""


def _published_session(facts: object, published_at: datetime) -> PublishedSession | None:
    if not isinstance(facts, Mapping):
        return None
    task, attempt, elapsed = facts.get("task"), facts.get("attempt"), facts.get("elapsed_seconds")
    if type(task) is not int or not isinstance(attempt, str) or not attempt:
        return None
    if isinstance(elapsed, bool) or not isinstance(elapsed, int | float) or not 0 <= elapsed < math.inf:
        return None
    return PublishedSession(
        task=task,
        attempt=attempt,
        phase=str(facts.get("phase") or ""),
        model=str(facts.get("model") or ""),
        started_at=published_at - timedelta(seconds=elapsed),
    )


def read_live_sessions(now: datetime) -> LiveInventory:
    """The newest worker's published sessions; a stale, missing or malformed list is unread, never empty."""
    row = FactoryFigures.objects.newest()
    if row is None:
        return LiveInventory()
    published_at, listed = row.published_at, row.live_sessions
    if (now - published_at).total_seconds() > STALE_AFTER_SECONDS:
        return LiveInventory(unread=f"the worker's session list is older than {STALE_AFTER_SECONDS}s")
    if not isinstance(listed, list):
        return LiveInventory(unread="the worker published no session list")
    sessions = [_published_session(facts, published_at) for facts in listed]
    readable = tuple(session for session in sessions if session is not None)
    unread = f"{len(sessions) - len(readable)} published sessions could not be read" if None in sessions else ""
    return LiveInventory(readable, unread)
