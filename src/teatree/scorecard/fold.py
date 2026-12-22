"""Split a window of time into classes: every moment belongs to exactly one, so the buckets add up."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise

from teatree.scorecard.classes import PRECEDENCE, CauseClass

_SECONDS_PER_HOUR = 3600.0


@dataclass(frozen=True, slots=True)
class Tag:
    """A stretch of time with a recorded cause."""

    start: datetime
    end: datetime
    cause: CauseClass
    label: str = ""


def fold(
    start: datetime, end: datetime, tags: Iterable[Tag], *, pr_opened_at: datetime | None
) -> dict[CauseClass, float]:
    """Hours per class over ``[start, end)``.

    Where tags overlap the class first in ``PRECEDENCE`` owns the overlap. Untagged time before the merge request
    is opened is the factory's; untagged time after it, outside a recorded wait, is UNCLASSIFIED.
    """
    clipped = [
        (max(tag.start, start), min(tag.end, end), tag.cause) for tag in tags if tag.end > start and tag.start < end
    ]
    clipped = [(lower, upper, cause) for lower, upper, cause in clipped if lower < upper]
    points = {start, end, *(point for lower, upper, _cause in clipped for point in (lower, upper))}
    if pr_opened_at is not None and start < pr_opened_at < end:
        points.add(pr_opened_at)
    hours = dict.fromkeys(CauseClass, 0.0)
    for lower, upper in pairwise(sorted(points)):
        covering = {cause for tag_lower, tag_upper, cause in clipped if tag_lower <= lower < tag_upper}
        cause = next((each for each in PRECEDENCE if each in covering), None)
        if cause is None:
            before_pr = pr_opened_at is None or lower < pr_opened_at
            cause = CauseClass.FACTORY if before_pr else CauseClass.UNCLASSIFIED
        hours[cause] += (upper - lower).total_seconds() / _SECONDS_PER_HOUR
    return hours
