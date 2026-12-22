"""A new head on an open MR: the one entry point that arms its review and the look that posts its note.

The factory calls this after a successful push. The ship loop catches pushes the hook missed. The pre-push hook
arms nothing, since a push that never lands would hold the MR's review lock. Mid-delivery the ticket's own review
follows and a finished ticket owes none, so only a ticketless branch and a ticket past its self-review get one. The
review is armed on that MR through the arm the PR sweep uses (``review_arming.arm_review``), so one review per head
however many callers fire, and the delayed look posts the head's self-review note once its verdict is recorded.
A head the ticket's own review passed before it was pushed gets its note queued while no evidence records it.
``review_owed_at`` is the one answer to whether a head may reach its MR, before the MR opens and on every push once
it is open.
"""

from teatree.core.forge_url import PlaceholderRow
from teatree.core.models import PullRequest, ReviewVerdict, Ticket
from teatree.core.models.self_review import SelfReview
from teatree.core.review.review_arming import ReviewArm, arm_review
from teatree.core.review.self_review_note import look_after_push, queue_unrecorded_note
from teatree.utils.url_slug import pr_ref_from_url


def on_no_delivery_ticket(ticket: Ticket | None) -> bool:
    """Whether the branch is ticketless: no ticket owns it, or only the ``auto:`` ticket of its own checkout."""
    return ticket is None or PlaceholderRow.holds(ticket.issue_url)


def past_self_review(ticket: Ticket) -> bool:
    return ticket.state == Ticket.State.SELF_REVIEWED or ticket.state not in Ticket.pre_ship_states()


def review_owed_at(ticket: Ticket, head: str, *, repo: str) -> str:
    """Why *head* of *ticket*'s branch in *repo* may not reach its MR yet; ``""`` once a passing review judged it.

    Before the ticket's own self-review the review that clears it is coming anyway, so nothing is queued here.
    """
    return SelfReview.owed_before_open(ticket, head, repo=repo, queue_review=past_self_review(ticket))


def look_at_pushed_head(ticket: Ticket, pr_url: str, head: str) -> str:
    """Arm the review of *head*, pushed onto the open MR *pr_url*, on that MR; a head a review judged gets none.

    A head the ticket's own review passed before the push gets the note no evidence records yet.
    """
    ref, head = pr_ref_from_url(pr_url), head.strip().lower()
    if ref is None or not head:
        return f"{pr_url!r} names no pull request head to review"
    if not _owes_a_look(ticket):
        return f"ticket {ticket.pk} is {ticket.state}: a pushed head gets no review of its own"
    if SelfReview.newest_at(ticket, head, repo=ref.slug) is not None:
        queue_unrecorded_note(ticket, head, repo=ref.slug)
        return f"{head[:12]} is already reviewed"
    if ReviewVerdict.objects.verdicts_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head):
        return f"{head[:12]} is already reviewed"
    dispatch = arm_review(ReviewArm(ref.slug, ref.pr_id, head, pr_url, ticket.overlay))
    if dispatch is None:
        return f"the review of {head[:12]} is not armed: in flight, recorded, out of retries or past the round cap"
    later = look_after_push(int(ticket.pk), pr_url, head)
    return f"reviewing task {dispatch.task_id} reviews {head[:12]} on {pr_url}; {later}"


def look_at_live_head(pr_url: str, head: str) -> str:
    """The tick's look at an own open MR: a live head no review judged gets what a push gives it."""
    ref = pr_ref_from_url(pr_url)
    if ref is None or not head:
        return ""
    ticket = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=pr_url)
    return "" if ticket is None else look_at_pushed_head(ticket, pr_url, head)


def _owes_a_look(ticket: Ticket) -> bool:
    if ticket.state in Ticket.inactive_states():
        return False
    return on_no_delivery_ticket(ticket) or past_self_review(ticket)
