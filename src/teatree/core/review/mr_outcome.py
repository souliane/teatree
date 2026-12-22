"""What the server did on a merge request after a review: its findings, its nits and the owner's approval.

The recorder writes it into the reviewing attempt's result when the review is recorded. A later retry (the follow-up
loop's approval, a hold's findings posted again, the merge gate's nits) updates the ticket's own records and leaves
this one as it was at recording. Every report of an attempt reads :func:`attempt_summary`, the server's facts first.
"""

import datetime as dt
from collections.abc import Mapping, MutableMapping
from enum import StrEnum
from typing import Self

from django.utils import timezone

MR_OUTCOME_KEY = "mr_outcome"
#: The parts, in the order a report names them.
PARTS = ("findings", "nits", "approval")

type OutcomeRecord = dict[str, str]


class ApprovalState(StrEnum):
    LANDED = "landed"
    REFUSED = "refused"
    NOT_ATTEMPTED = "not_attempted"
    FAILED = "failed"

    @classmethod
    def named(cls, value: object) -> Self | None:
        return next((state for state in cls if state.value == value), None)


class PublicationState(StrEnum):
    NONE = "none"
    POSTED = "posted"
    NOT_POSTED = "not_posted"


def outcome_record(state: ApprovalState | PublicationState, reason: str = "") -> OutcomeRecord:
    return {"state": str(state), "reason": reason.strip(), "recorded_at": timezone.now().isoformat()}


def stamp(result: MutableMapping[str, object], part: str, record: Mapping[str, str]) -> None:
    """Write what the server did for *part* into the attempt's *result*."""
    outcome = result.get(MR_OUTCOME_KEY)
    parts = dict(outcome) if isinstance(outcome, Mapping) else {}
    parts[part] = dict(record)
    result[MR_OUTCOME_KEY] = parts


def server_facts(result: object) -> str:
    """One line of what the server did as it was recorded, ``""`` for a result that records none."""
    outcome = result.get(MR_OUTCOME_KEY) if isinstance(result, Mapping) else None
    if not isinstance(outcome, Mapping):
        return ""
    said: list[str] = []
    times: list[dt.datetime | None] = []
    for part in PARTS:
        entry = outcome.get(part)
        if isinstance(entry, Mapping):
            state, reason = str(entry.get("state") or "").replace("_", " "), str(entry.get("reason") or "")
            said.append(f"{part} {state}" + (f" ({reason})" if reason else ""))
            times.append(_recorded_at(entry))
    facts = "; ".join(said)
    recorded = max(filter(None, times), default=None)
    return f"as recorded {recorded:%Y-%m-%d %H:%M} UTC: {facts}" if recorded and facts else facts


def _recorded_at(entry: Mapping[str, object]) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(entry.get("recorded_at") or "")).astimezone(dt.UTC)
    except ValueError:
        return None


def attempt_summary(result: object) -> str:
    """What a report shows for an attempt: the server's facts, then the run's own summary."""
    summary = str(result.get("summary") or "") if isinstance(result, Mapping) else ""
    facts = server_facts(result)
    return f"{facts}. {summary}" if facts and summary else facts or summary


__all__ = [
    "MR_OUTCOME_KEY",
    "PARTS",
    "ApprovalState",
    "OutcomeRecord",
    "PublicationState",
    "attempt_summary",
    "outcome_record",
    "server_facts",
    "stamp",
]
