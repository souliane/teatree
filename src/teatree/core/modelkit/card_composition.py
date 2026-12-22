"""What the card composer recorded on an owner card: its failed wordings, a verdict holding it, and its release.

A card its rewrites left in breach of the wording rules goes out as written, with the breaches noted on it.
"""

from collections.abc import Mapping
from datetime import datetime

from django.db.models import Q

FAILURES_KEY = "composition_failures"
ERROR_KEY = "composition_error"
FAILED_AT_KEY = "composition_failed_at"
WORDED_KEY = "composed_question"
FALLBACK_KEY = "composition_fallback"
HANDED_KEY = "composition_handed"
RELEASED_KEY = "composition_released"
#: The wording rules a card breaks and goes out with: set once it is due to be sent that way.
AS_WRITTEN_KEY = "sent_as_written"
FIELDS = frozenset(
    {FAILURES_KEY, ERROR_KEY, FAILED_AT_KEY, WORDED_KEY, FALLBACK_KEY, HANDED_KEY, RELEASED_KEY, AS_WRITTEN_KEY}
)
#: How often a card is worded before it goes out in its recorded wording.
MAX_COMPOSE_FAILURES = 3
UNCHECKED = "the card asks before checking what a tool can read: "
MANUAL_STEP = "an option hands the admin a manual step: "


def wording_failures(evidence: object) -> int:
    """How many times the model lane failed to word the card; a verdict holding it is not one of them."""
    count = evidence.get(FAILURES_KEY, 0) if isinstance(evidence, Mapping) else 0
    return count if isinstance(count, int) else 0


def goes_out_as_written(evidence: object) -> bool:
    """Whether a breach of the wording rules is noted on the card, so that no send keeps it back for one."""
    return isinstance(evidence, Mapping) and bool(evidence.get(AS_WRITTEN_KEY))


def investigation_hold(evidence: object) -> str:
    """The verdict holding a card back; empty when there is none, it was released, or a clean wording replaced it."""
    if not isinstance(evidence, Mapping) or RELEASED_KEY in evidence:
        return ""
    verdict = str(evidence.get(ERROR_KEY, ""))
    if not verdict.startswith((UNCHECKED, MANUAL_STEP)):
        return ""
    return "" if WORDED_KEY in evidence and FALLBACK_KEY not in evidence else verdict


def held_q() -> Q:
    """:func:`investigation_hold` as a database filter; only ever filter by it, since a missing key reads as NULL."""
    verdict = Q(**{f"evidence__{ERROR_KEY}__startswith": UNCHECKED}) | Q(
        **{f"evidence__{ERROR_KEY}__startswith": MANUAL_STEP}
    )
    reworded = Q(evidence__has_key=WORDED_KEY) & ~Q(evidence__has_key=FALLBACK_KEY)
    return verdict & ~Q(evidence__has_key=RELEASED_KEY) & ~reworded


def postable(composed_at: datetime | None, evidence: object) -> bool:
    return composed_at is not None and not investigation_hold(evidence)


__all__ = [
    "AS_WRITTEN_KEY",
    "ERROR_KEY",
    "FAILED_AT_KEY",
    "FAILURES_KEY",
    "FALLBACK_KEY",
    "FIELDS",
    "HANDED_KEY",
    "MANUAL_STEP",
    "MAX_COMPOSE_FAILURES",
    "RELEASED_KEY",
    "UNCHECKED",
    "WORDED_KEY",
    "goes_out_as_written",
    "held_q",
    "investigation_hold",
    "postable",
    "wording_failures",
]
