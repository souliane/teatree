"""The factory's own latest review of a head holds it: no review is requested over it, and no answer waives that."""

from teatree.core.models import ReviewVerdict, Ticket
from teatree.core.models.self_review import SelfReview

#: The refusals no answer waives: the factory's own latest review of the head holds it, or no review of it exists yet.
OWN_REVIEW_HOLDS = "own_review_holds"
TICKET_NOT_REVIEWED = "ticket_not_reviewed"
#: A hold note of the factory's own review of an earlier head still stands on the merge request.
HOLD_NOTE_STANDS = "hold_note_stands"
#: The merge request's own title or description fails its overlay's check and could not be rewritten: it is repaired.
OWN_TEXT_UNREPAIRED = "own_text_unrepaired"
#: The merge request's own title and description could not be read, so their check waits.
OWN_TEXT_UNREADABLE = "own_text_unreadable"
#: The forge's head of the merge request could not be read, so no request binds to it yet.
HEAD_UNREADABLE = "head_unreadable"
#: The forge's head moved between the request's judgement and its send: the next pass judges the new head.
HEAD_MOVED = "head_moved"


def own_review_hold(ticket: Ticket | None, *, slug: str, pr_id: int, head_sha: str) -> str:
    """Why the factory's own latest review of *head_sha* holds the merge request, or ``""``; the run fixes it first."""
    head = head_sha.strip().lower()
    if not head:
        return ""
    if ReviewVerdict.objects.unreconciled_holds_at(slug=slug, pr_id=pr_id, head_sha=head):
        return f"the factory's own review holds {slug}!{pr_id} at {head[:12]}"
    review = SelfReview.newest_at(ticket, head, repo=slug) if ticket is not None else None
    if review is not None and not review.passed:
        return f"the factory's own code review of {head[:12]} left findings to fix first"
    return ""
