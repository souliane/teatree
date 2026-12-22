"""The ownership fields shared by a renewal, a terminal write and a checkpoint."""

from typing import TYPE_CHECKING, NotRequired

from django.db.models import Q, Value
from django.db.models.functions import JSONObject
from django.utils import timezone

from teatree.core.claim_liveness import RELEASED_CLAIM, ClaimIdentity
from teatree.core.managers_task_claim import _claimable_now_q

if TYPE_CHECKING:
    from teatree.core.models.task import Task


class _ClaimFields(ClaimIdentity):
    status: NotRequired[str]


def claim_fields(task: "Task", *, renewal: bool = False) -> _ClaimFields:
    """The ownership fields a write compares against the live row."""
    fields: _ClaimFields = {
        "claimed_by": task.claimed_by,
        "claimed_by_session": task.claimed_by_session,
        "claimed_at": task.claimed_at,
    }
    if renewal or task.status == task.Status.CLAIMED:
        fields["status"] = task.Status.CLAIMED
    return fields


def claim_generation(task: "Task") -> str:
    """The token naming ONE claim of *task*, re-minted by every (re)claim.

    What a claimer hands back to terminalize the unit it was given. The
    ``(claimed_by, claimed_by_session, claimed_at)`` triple is the same generation
    :func:`renew_lease` and :func:`complete_claimed` guard on; rendering it as one
    opaque string is what lets a caller that does NOT hold the claim-time instance
    — an out-of-process ``tasks record-attempt`` reading the row fresh — still
    prove which generation it was dispatched under. ``""`` for an unclaimed row.
    """
    fields = claim_fields(task)
    if (claimed_at := fields["claimed_at"]) is None:
        return ""
    return "|".join((fields["claimed_by"], fields["claimed_by_session"], claimed_at.isoformat()))


def locked_run_task(task: "Task", *, or_due: bool = False, allow_unclaimed: bool = False) -> "Task | None":
    """Lock a row this run can settle inside the caller's transaction."""
    holders = Q(pk__in=[])
    claimed = task.claimed_at is not None and task.status == task.Status.CLAIMED
    if claimed:
        holders = Q(**claim_fields(task, renewal=True))
    elif allow_unclaimed:
        holders = Q(**{**claim_fields(task), "status": task.status}, not_before=task.not_before)
    if or_due and claimed:
        stamp = JSONObject(**{name: Value(value) for name, value in claim_fields(task).items() if name != "status"})
        released = {**RELEASED_CLAIM, "orphaned_claim": stamp}
        holders |= Q(status=task.Status.PENDING, **released) & _claimable_now_q(timezone.now())
    locked = type(task).objects.select_for_update()  # select-for-update: caller-atomic
    return locked.filter(holders, pk=task.pk).first()
