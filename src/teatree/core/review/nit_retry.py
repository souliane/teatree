"""A nit publication left pending or failed at a head is published again, by the merge gate or the review-done scan.

One refused for its wording is attempted again only once its text changes.
"""

from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.ticket import Ticket
from teatree.core.review.nit_lane import NitLaneError, NitPoint, colleague_nit_post_hold, review_nits
from teatree.core.review.nit_publish import (
    nit_publication_status,
    nit_wording_refused,
    pr_url_for_nits,
    publish_nits_with_marker,
)

_OWED = frozenset({"pending", "failed"})


def review_nit_points(ticket: Ticket, head_sha: str) -> tuple[NitPoint, ...]:
    """The nits of every review the ticket recorded at *head_sha*, each once."""
    reviews = ReviewVerdict.objects.filter(ticket=ticket, reviewed_sha=head_sha)
    return tuple(dict.fromkeys(point for review in reviews for point in review_nits(review.structured_findings)))


def retry_owed_nits(ticket: Ticket, head_sha: str, points: tuple[NitPoint, ...], *, pr_url: str | None = None) -> bool:
    """Publish *points* again when their publication at *head_sha* is owed; ``False`` when it is not.

    Owed is pending or failed, unless it failed on the wording *points* still carry. A failure raises as the publication
    does, with the marker left failed. A colleague review's publication the on-behalf gate left pending raises, before
    any forge read or send audit, while it holds.
    """
    status = nit_publication_status(ticket, head_sha)
    if not points or status not in _OWED or nit_wording_refused(ticket, head_sha, points):
        return False
    pending_colleague_post = status == "pending" and ticket.role == Ticket.Role.REVIEWER
    if pending_colleague_post and (held := colleague_nit_post_hold(pr_url or pr_url_for_nits(ticket, head_sha))):
        raise NitLaneError(held)
    publish_nits_with_marker(ticket, head_sha, points, pr_url=pr_url)
    return True
