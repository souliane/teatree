"""The identity a review dispatch is recorded under, and the lane an identity stands for."""

import re

from teatree.core.models.reviewer_identity import normalize_reviewer_identity


def assigned_reviewer_identity(pr_id: int) -> str:
    """The identity the DISPATCH gives a headless review of ``pr_id``.

    Per PULL REQUEST, never per task: same-verdict re-records under the normalized
    identity stay idempotent, while a pass cannot overwrite a hold at that head.
    """
    return f"cold-reviewer-{pr_id}"


def pre_open_reviewer_identity(pr_id: int) -> str:
    """The identity an adopted pre-open self-review is recorded under: a lane of its own beside the cold review's."""
    return f"{assigned_reviewer_identity(pr_id)}-pre-open"


_ANSWERED_SUFFIX = re.compile(r"-answered-\d+$")


def reviewer_lane(identity: str) -> str:
    """The reviewer *identity* stands for; an answered-hold re-assignment is the same lane as the one it follows."""
    return _ANSWERED_SUFFIX.sub("", normalize_reviewer_identity(identity))
