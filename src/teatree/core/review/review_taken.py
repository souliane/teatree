"""The broadcast scanner's forge-side answer to "somebody else already took this review".

It is the start decision's own forge rule (:func:`teatree.core.review.nag_owed.forge_review_activity`, which the
pristine check reads too), told as the three answers the scanner's probe needs.
"""

import logging
from collections.abc import Iterable
from enum import StrEnum

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.review.nag_owed import ForgeReviewActivity, forge_review_activity
from teatree.utils.throttled_log import warn_throttled
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


class ReviewTaken(StrEnum):
    TAKEN = "taken"
    FREE = "free"
    UNKNOWN = "unknown"


def review_taken_by_other(
    pr_url: str,
    *,
    self_identities: Iterable[str],
    host: CodeHostBackend | None,
) -> ReviewTaken:
    """``TAKEN`` on a person's approval or review outside *self_identities*; ``UNKNOWN`` when it cannot be read."""
    if pr_ref_from_url(pr_url) is None or host is None:
        return ReviewTaken.UNKNOWN
    try:
        activity = forge_review_activity(pr_url, host, also_ignore=self_identities)
    except Exception as exc:  # noqa: BLE001 — an unread MR must never read as FREE; the caller defers, never duplicates.
        warn_throttled(logger, f"review-taken-probe:{pr_url}", "review-taken probe failed for %s: %s", pr_url, exc)
        return ReviewTaken.UNKNOWN
    return ReviewTaken.FREE if activity is ForgeReviewActivity.NONE else ReviewTaken.TAKEN


__all__ = ["ReviewTaken", "review_taken_by_other"]
