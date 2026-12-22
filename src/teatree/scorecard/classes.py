"""The classes a lost interval or a failure is attributed to, and which of them are scored."""

from enum import StrEnum


class CauseClass(StrEnum):
    FACTORY = "factory"
    OWN_INFRA = "own_infra"
    EXTERNAL_OWNER = "external_owner"
    EXTERNAL_REVIEW = "external_review"
    EXTERNAL_OUTAGE = "external_outage"
    UNCLASSIFIED = "unclassified"


#: Scored: the factory's own time, and the time its own host cost it (shown apart, never hidden).
SCORED = frozenset({CauseClass.FACTORY, CauseClass.OWN_INFRA})
EXTERNAL = frozenset({CauseClass.EXTERNAL_OWNER, CauseClass.EXTERNAL_REVIEW, CauseClass.EXTERNAL_OUTAGE})

#: Where tagged intervals overlap, the first class of this order owns the overlap.
PRECEDENCE = (
    CauseClass.EXTERNAL_OWNER,
    CauseClass.EXTERNAL_REVIEW,
    CauseClass.EXTERNAL_OUTAGE,
    CauseClass.OWN_INFRA,
    CauseClass.FACTORY,
    CauseClass.UNCLASSIFIED,
)
