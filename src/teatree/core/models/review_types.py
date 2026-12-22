"""Persisted keys a reviewer ticket keeps about the review the factory took on, and why it waits."""

from typing import TypedDict


class TicketReviewExtra(TypedDict, total=False):
    reviewed_sha: str
    # A request that names the owner, or that the owner made by hand, stays exempt from the cap on later heads.
    review_origin: str
    review_admitted_sha: str
    # The owner-zone day the admission gave this ticket an automatic slot; the day of the one skip line, and why.
    review_slot_day: str
    review_skip_day: str
    review_skip_reason: str
    #: The head a skip held the review at: it is not offered again until the head moves or the hold lifts.
    review_skip_head: str
    review_window_after_attempt: int
