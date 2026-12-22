"""Reviewer state vocabulary — a pure leaf the models read without an up-edge.

``Ticket`` records ``last_review_state`` from this enum; before, it
imported ``ReviewState`` from ``teatree.core.backend_protocols`` via a deferred
function-scoped import (an intra-``core`` up-edge, since the models are the
lowest stratum). Moving the enum DOWN into ``modelkit`` (``depends_on = []``)
lets the models import it at module level with no up-edge. ``backend_protocols``
re-exports it (identity-preserved) so every external consumer — the github /
gitlab backends, the reviewer scanner, the loop — keeps importing the same
object from the same path.
"""

from enum import StrEnum

from django.db.models import BigIntegerField, Case, Func, Q, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import Exact, In, Regex


class ReviewState(StrEnum):
    """A reviewer's current state on a single pull/merge request.

    Used by ``CodeHostBackend.get_review_state`` and by
    ``ReviewerPrsScanner`` to detect approval dismissals — e.g. when a
    forge invalidates a prior approval on force-push, or when a reviewer
    is re-requested after being dismissed.
    """

    NONE = "none"
    PENDING = "pending"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    DISMISSED = "dismissed"
    # The reviewer concluded an external review with no postable/approvable
    # action (e.g. a bot MR there is nothing to comment on or approve).
    # Distinct from APPROVED so the dedup never hides a future genuine
    # review, yet terminal so the reviewing task stops re-queueing.
    REVIEWED_NO_ACTION = "reviewed_no_action"
    # The factory posted a review of its own. Terminal like REVIEWED_NO_ACTION, but
    # never a forge observation, so it is not APPROVED.


#: Forge observations that discharge a review on their own. The at-head dedup and the
#: moved-head watch both read it, and must agree on what "already reviewed" means.
DISCHARGED_REVIEW_STATES: frozenset[str] = frozenset(
    {ReviewState.APPROVED.value, ReviewState.REVIEWED_NO_ACTION.value},
)

#: The last attempt pk before a re-arm, so the attempts after it belong to the head that re-arm aimed the review at.
REVIEW_WINDOW_KEY = "review_window_after_attempt"
#: Eighteen digits always fit a bigint, so the cast of a matching window never overflows.
_WHOLE_NUMBER = r"^-?[0-9]{1,18}$"


def review_discharged_at(extra: object, head_sha: str) -> bool:
    """Whether the review at *head_sha* is done: the factory discharged it, or the forge reports it terminal there.

    A blank head cannot confirm parity, so it never reads as done.
    """
    if not head_sha or not isinstance(extra, dict):
        return False
    if extra.get("discharged_sha") == head_sha:
        return True
    return extra.get("last_review_state") in DISCHARGED_REVIEW_STATES and reviewed_head(extra) == head_sha


def reviewed_head(extra: object) -> str:
    """The head the factory last took the review on at: the one record a pushed head is judged against."""
    head = extra.get("reviewed_sha") if isinstance(extra, dict) else None
    return head.strip() if isinstance(head, str) else ""


def head_moved_past_review(extra: object, head: str) -> bool:
    """Whether *head* is another head than the one :func:`reviewed_head` records."""
    return head.strip().casefold() != reviewed_head(extra).casefold()


def review_window_start(extra: object) -> int | None:
    window = extra.get(REVIEW_WINDOW_KEY) if isinstance(extra, dict) else None
    return window if type(window) is int else None


def _extra_text(path: str, key: str) -> Coalesce:
    return Coalesce(KeyTextTransform(key, f"{path}extra"), Value(""), output_field=TextField())


def reviewed_head_sql(path: str = "") -> Coalesce:
    """SQL for :func:`reviewed_head` on the ticket at *path*, ``""`` when it names none."""
    return _extra_text(path, "reviewed_sha")


def armed_head_undischarged(path: str = "") -> Q:
    """SQL for a set ``reviewed_sha`` that :func:`review_discharged_at` does not call done, on the ticket at *path*."""
    armed = reviewed_head_sql(path)
    return (
        ~Q(Exact(armed, ""))
        & ~Q(Exact(_extra_text(path, "discharged_sha"), armed))
        & ~Q(In(_extra_text(path, "last_review_state"), sorted(DISCHARGED_REVIEW_STATES)))
    )


def has_reviewed_head(path: str = "") -> Q:
    """SQL for a ticket at *path* whose :func:`reviewed_head` names a head."""
    return ~Q(Exact(reviewed_head_sql(path), ""))


def review_window_after(path: str = "") -> Case:
    """SQL for :func:`review_window_start` on the ticket at *path*; ``NULL`` wherever that answers ``None``."""
    window = KeyTextTransform(REVIEW_WINDOW_KEY, f"{path}extra")
    json_type = Func(KeyTransform(REVIEW_WINDOW_KEY, f"{path}extra"), function="jsonb_typeof", output_field=TextField())
    whole_number = Q(Exact(json_type, "number")) & Q(Regex(window, _WHOLE_NUMBER))
    return Case(When(whole_number, then=Cast(window, BigIntegerField())), output_field=BigIntegerField())


#: The head a colleague's review was admitted at; it goes on there while the review aims at it.
ADMITTED_HEAD_KEY = "review_admitted_sha"
