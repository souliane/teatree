"""Whether our merge request may be asked for review at its live head: the one gate every ask passes.

The first request, a re-request after a push and a resume after a pause all bind to the head the forge shows now, and
wait for the factory's own clean review of it: no own hold, a reviewed state, a ``merge_safe`` review bound to that
head and no hold note of an earlier head left standing. A missing review is armed, never adopted, and nothing here
asks anyone.
"""

import logging
from dataclasses import dataclass
from functools import partial

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_host_factory import code_host_serving
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE
from teatree.core.models import RedMrFixAttempt, ReviewVerdict, Ticket
from teatree.core.publishing.egress_observer import forge_write_or_preview
from teatree.core.review.mr_state_question import AWAITING_COLD_REVIEW
from teatree.core.review.own_review_hold import (
    HEAD_UNREADABLE,
    HOLD_NOTE_STANDS,
    OWN_REVIEW_HOLDS,
    TICKET_NOT_REVIEWED,
    own_review_hold,
)
from teatree.core.review.self_review_note import is_hold_note, queue_unrecorded_note
from teatree.core.review.verdict_findings_publish import supersede_hold_note
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.loop.scanners.pr_sweep_decision import head_review_state
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

#: The forge write a preview reports when the clean review takes a standing hold note over.
HOLD_NOTE_TAKE_OVER = "hold_note_take_over"
#: The signal a refused, unrewritten text of our merge request raises: routed to the fix agent.
TEXT_REFUSED_KIND = "my_pr.text_refused"
HEAD_UNREAD: tuple[str, str] = (
    HEAD_UNREADABLE,
    "request review waits: the merge request's live head could not be read, so nothing binds to it.",
)


def resolved_ticket(ticket_id: str) -> Ticket | None:
    try:
        return Ticket.objects.resolve(ticket_id) if ticket_id else None
    except Ticket.DoesNotExist:
        return None


def owning_ticket_id(mr_url: str) -> str:
    """The ticket the merge request's gates read, ``""`` when no ticket owns it."""
    ref = pr_ref_from_url(mr_url)
    ticket = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id) if ref else None
    return str(ticket.pk) if ticket else ""


def live_head(host: CodeHostBackend | None, mr_url: str) -> str:
    """The merge request's head on the forge now; ``""`` when it cannot be read."""
    if (ref := pr_ref_from_url(mr_url)) is None or host is None:
        return ""
    try:
        head = host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)
    except Exception:
        logger.warning("the head of %s could not be read, so its review request waits", mr_url, exc_info=True)
        return ""
    return "" if head == HEAD_SHA_UNREADABLE else head


def bound_head(mr_url: str, *, overlay_name: str) -> str:
    """The live head a review request binds to: every gate and the post read this one, never a caller's view."""
    return live_head(code_host_serving(mr_url, overlay_name), mr_url)


def own_review_hold_block(ticket_id: str, head_sha: str, *, mr_url: str) -> str:
    """Why the factory's own latest review of *head_sha* holds the request, or ``""``; the run fixes it first."""
    if (ref := pr_ref_from_url(mr_url)) is None:
        return ""
    hold = own_review_hold(resolved_ticket(ticket_id), slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha)
    return f"request review refused: {hold}." if hold else ""


def review_gate_refusal(ticket_id: str, head_sha: str, *, mr_url: str, overlay_name: str) -> tuple[str, str] | None:
    """The factory's own review first: its hold of the head, no review, none clean bound to it. No answer waives."""
    if hold := own_review_hold_block(ticket_id, head_sha, mr_url=mr_url):
        return OWN_REVIEW_HOLDS, hold
    if unreviewed := _reviewed_state_block(ticket_id, head_sha, mr_url=mr_url):
        return TICKET_NOT_REVIEWED, unreviewed
    if unbound := _head_review_block(head_sha, mr_url=mr_url, overlay_name=overlay_name):
        return AWAITING_COLD_REVIEW, unbound
    return None


def hold_note_block(host: CodeHostBackend | None, head_sha: str, *, mr_url: str) -> str:
    """Why a hold note of the factory's own review still stands on the merge request, or ``""``; it only reads.

    Called once the head's own review is clean, which takes any hold note over; an unread list of notes waits.
    """
    if (ref := pr_ref_from_url(mr_url)) is None or host is None:
        return "request review waits: the merge request's notes have no forge to be read from."
    try:
        notes = host.list_pr_comments(repo=ref.slug, pr_iid=ref.pr_id)
    except Exception:
        logger.warning("the notes of %s could not be read, so its review request waits", mr_url, exc_info=True)
        return "request review waits: the merge request's notes could not be read, so no hold note is ruled out."
    if not any(is_hold_note(str(note.get("body") or "")) for note in notes):
        return ""
    return f"request review waits: a hold note stands; the clean review of {head_sha[:12]} takes it over first."


def hold_note_after_takeover(host: CodeHostBackend | None, head: str, *, mr_url: str) -> str:
    """Why a hold note still stands once the clean review at *head* took over any standing one, or ``""``."""
    if not hold_note_block(host, head, mr_url=mr_url):
        return ""
    take_over_hold_notes(head, mr_url=mr_url)
    return hold_note_block(host, head, mr_url=mr_url)


def take_over_hold_notes(head: str, *, mr_url: str) -> None:
    """Let the clean review recorded at *head* take over every hold note still standing on our merge request."""
    if (ref := pr_ref_from_url(mr_url)) is None:
        return
    authorizing = head_review_state(slug=ref.slug, pr_id=ref.pr_id, head_sha=head).authorizing_verdict
    if authorizing is not None:
        clean = ReviewVerdict.objects.get(pk=authorizing[0])
        forge_write_or_preview(mr_url, HOLD_NOTE_TAKE_OVER, partial(supersede_hold_note, clean, a_note_stands=True))


@dataclass(frozen=True, slots=True)
class AskAgain:
    """Whether our merge request may be asked again for review, judged at *head*; *refusal* says why not."""

    head: str
    refusal: tuple[str, str] | None = None

    def still_at_head(self, mr_url: str, *, overlay_name: str) -> str:
        """Why the ask may not go out now that the forge is read again right before it, or ``""``."""
        if not (now := bound_head(mr_url, overlay_name=overlay_name)):
            return HEAD_UNREAD[1]
        return "" if now == self.head else f"{mr_url} moved off {self.head[:12]}; the next pass judges its new head"


def ask_review_again(mr_url: str, *, overlay_name: str) -> AskAgain:
    """Our merge request asked again for review at its live head: a re-request after a push, a resume after a pause.

    Each passes the gate a first request passes, on the same head, and reads that head again right before it posts.
    """
    host = code_host_serving(mr_url, overlay_name)
    if not (head := live_head(host, mr_url)):
        return AskAgain(head, HEAD_UNREAD)
    if refusal := review_gate_refusal(owning_ticket_id(mr_url), head, mr_url=mr_url, overlay_name=overlay_name):
        return AskAgain(head, refusal)
    if standing := hold_note_after_takeover(host, head, mr_url=mr_url):
        return AskAgain(head, (HOLD_NOTE_STANDS, standing))
    return AskAgain(head)


def _head_review_block(head_sha: str, *, mr_url: str, overlay_name: str) -> str:
    """Why no clean review of the factory's own is recorded at *head_sha* yet, or ``""``; one review is armed.

    It only reads: a verdict is recorded by the review path that checked the head, never adopted here.
    """
    if (ref := pr_ref_from_url(mr_url)) is None or not head_sha.strip():
        return "request review waits: the merge request's head is unknown, so no review of it can be read."
    if head_review_state(slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha).authorizing_verdict is not None:
        return ""
    AutoReviewTaskDispatcher().enqueue(
        slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha, pr_url=mr_url, overlay=overlay_name
    )
    return f"request review waits: no clean review of the factory's own is bound to {head_sha[:12]} yet; it is armed."


def _reviewed_state_block(ticket_id: str, head_sha: str, *, mr_url: str) -> str:
    """The review-state block message, or ``""`` when allowed; a blocked ticket's owed note is queued.

    A merge request no ticket owns has no FSM state or review evidence to read and
    skips the gate; an unknown ticket is itself a block with actionable steering.
    """
    from teatree.core.gates.review_request_state_gate import check_reviewed_state

    if not ticket_id:
        return ""
    try:
        ticket = Ticket.objects.resolve(ticket_id)
    except Ticket.DoesNotExist:
        return f"request review refused: ticket {ticket_id!r} not found (review-state gate needs a ticket)."
    block = check_reviewed_state(ticket)
    if block and (ref := pr_ref_from_url(mr_url)) is not None:
        queue_unrecorded_note(ticket, head_sha, repo=ref.slug)
    return block


def text_repair_signal(mr_url: str, *, head: str, overlay: str, detail: str, listing: RawAPIDict) -> ScanSignal:
    """Our merge request's text refused and not rewritten: the fix agent rewrites it at *head*, and nobody is asked."""
    return ScanSignal(
        kind=TEXT_REFUSED_KIND,
        summary=f"{mr_url}: {detail}",
        payload={
            "pr_url": mr_url,
            "head_sha": head,
            "overlay": overlay,
            "fix_kind": RedMrFixAttempt.Kind.TEXT_CHECK,
            "refusal": detail,
            "raw": listing,
        },
    )
