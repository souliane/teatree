"""A head a colleague approved is not reviewed again by the factory, and the factory pushes nothing onto it.

The approval stands for that review, and any push would reset it: only the owner's order on that merge request lifts it,
or, for a push, the fix of a reason the merge request cannot merge without. A head its merge queue holds takes no push
either, since a push takes it off the queue.
"""

from dataclasses import dataclass, replace

from teatree.core.modelkit.phases import merge_fix_round_key
from teatree.core.models import BranchUpdateAttempt, RedMrFixAttempt, Task
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity, is_non_reviewer_role
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.owner_order import owner_order
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError

NOTHING_TO_PUSH = "nothing to push onto a held merge request"
APPROVAL_UNREAD = "the approval state of "
QUEUE_UNREAD = "the merge queue state of "
HEAD_UNREAD = "the live head of "
MERGE_REWORK = "the fix its merge checks asked for"
OWNER_ORDER = "the owner's order on it"
FRESHNESS = "the update from its target branch that its merge needs"

_FIX_NAMES = {
    RedMrFixAttempt.Kind.CI_RED: "the fix of its failed pipeline",
    RedMrFixAttempt.Kind.MERGE_CONFLICT: "the resolution of its merge conflict",
    RedMrFixAttempt.Kind.REVIEW_FINDINGS: "the fix of a colleague's blocking review threads",
}
PUSH_FIXES = frozenset(_FIX_NAMES)
MERGE_FORWARD_FIXES = frozenset({RedMrFixAttempt.Kind.MERGE_CONFLICT})


def colleague_approved(url: str, head: str) -> str:
    """Who approved *head* of *url* in a way that counts here, ``""`` if nobody; raises when the forge cannot say."""
    hook = next(filter(None, (overlay.approved_at_head for overlay in get_all_overlays().values())), None)
    return "" if hook is None else str(hook(url, head))


def approver_when_readable(url: str, head: str) -> str:
    """:func:`colleague_approved` for a reader that decides no push: an unanswered read is nobody."""
    try:
        return colleague_approved(url, head)
    except ForgeHeadUnreadableError:
        return ""


def counted_approver_at(identity: str, url: str, head: str) -> bool:
    """*identity* is the approver the product-merge rule counts at *head*: a clear names no other forge approver."""
    if is_non_reviewer_role(identity) or is_independent_reviewer_identity(identity):
        return False
    return approver_when_readable(url, head).strip().casefold() == identity.strip().casefold()


def approved_head_push_refusal(url: str, head: str) -> str:
    """Why no fix round starts on *head* of *url*, or ``""``: a colleague approved it and no order lifts it."""
    if not url or not head or owner_order(url) is not None or not (approver := approver_when_readable(url, head)):
        return ""
    return f"{approver} approved {head[:8]}, and a push would reset that approval"


@dataclass(frozen=True, slots=True)
class HeadPush:
    """What holds a merge request's live head against a push, and the blocking reason that lets one through."""

    hold: str = ""
    reason: str = ""
    unread: bool = False

    @property
    def refusal(self) -> str:
        if not self.hold or self.reason:
            return ""
        return (
            f"{self.hold}; the push waits"
            if self.unread
            else f"{NOTHING_TO_PUSH}: {self.hold}, and a push would reset it"
        )

    @property
    def line(self) -> str:
        return self.refusal or (
            f"a push may go onto it although {self.hold}: it carries {self.reason}" if self.hold else ""
        )


def _head_hold(url: str, head: str) -> HeadPush:
    """What holds *head* of *url* against a push, its blocking reason not yet read: an approval, then its queue."""
    try:
        if approver := colleague_approved(url, head):
            return HeadPush(hold=f"{approver} approved {head[:8]}")
    except ForgeHeadUnreadableError as unread:
        return HeadPush(hold=f"{APPROVAL_UNREAD}{url} could not be read ({unread})", unread=True)
    if (hook := next(filter(None, (overlay.train_car for overlay in get_all_overlays().values())), None)) is None:
        return HeadPush()
    if (car := hook(url)) is None:
        return HeadPush(hold=f"{QUEUE_UNREAD}{url} could not be read", unread=True)
    return HeadPush(hold=f"{head[:8]} is in its merge queue") if car else HeadPush()


def blocking_reason(url: str, head: str, fixes: frozenset[str]) -> str:
    """The recorded reason *url* cannot merge at *head* without a push, ``""`` when none is recorded."""
    if owner_order(url) is not None:
        return OWNER_ORDER
    claimed = RedMrFixAttempt.claimed_at(url, head).filter(kind__in=fixes)
    if kind := claimed.values_list("kind", flat=True).first():
        return _FIX_NAMES[RedMrFixAttempt.Kind(kind)]
    if Task.objects.filter(
        ticket__pull_requests__url=url, execution_reason__contains=merge_fix_round_key(head)
    ).exists():
        return MERGE_REWORK
    return FRESHNESS if BranchUpdateAttempt.objects.filter(pr_url=url, head_sha=head).exists() else ""


def head_push(url: str, head: str, *, fixes: frozenset[str] = PUSH_FIXES) -> HeadPush:
    """Whether a push may go onto *head*, the live head of the merge request at *url*, and why.

    An approval or merge queue state the forge cannot answer holds the head as an approval would, so only a blocking
    fix goes onto it.
    """
    if not url or not head or not (held := _head_hold(url, head)).hold:
        return HeadPush()
    return replace(held, reason=blocking_reason(url, head, fixes))
