"""Post the review-DONE Slack ack from the FSM fact, not from a CLI call.

The two-step review pickup (:mod:`teatree.loop.review_claim`) places no ``:eyes:`` at
discovery, then ``:eyes:`` + a verdict emoji on the MR's broadcast message once a review
actually lands. The ack follows the ticket state, not an optional command: a review can
post its findings and complete its task without ``t3 <overlay> review record``, and then
no ``ReviewVerdict`` row exists for ``emit_review_done_reactions`` to react to.

This scanner binds the ack to the durable fact: a reviewer-role ticket that reached
``REVIEW_DELIVERED`` has a review recorded. Which reactions are true of it is the review
flow's answer (``docs/blueprint/review-flow.md``), and blockers the flow says are still
owed and nits whose publication was left pending or failed are posted here first.

Bounded, idempotent, and never a backfill burst:

* Only tickets whose reviewing task completed within ``max_age_hours`` are
    considered, so enabling this does not re-react across the whole history.
* ``emit_review_done_reactions`` skips an emoji the factory's own identity already
    holds or the :class:`OutboundClaim` ledger settled (placed, or refused for good), and
    places nothing on a message this instance did not handle, so a later tick is a no-op.
* Reacting routes through ``OnBehalfSlackEgress`` like every other
    colleague-surface post, so the on-behalf gate and audit still apply.
* Only a review delivered within ``_RECEIPT_WINDOW`` sends the owner a DM receipt; an
    older one, which can only be a backlog catch-up, reacts silently.
* An MR that was never broadcast to Slack has no message to react on;
    ``emit_review_done_reactions`` returns ``[]`` and nothing is posted.
"""

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, cast

from django.utils import timezone

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.colleague_actions import REVIEW_DONE_REACTION
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head
from teatree.core.review.review_flow import GitLabAction, ReviewState
from teatree.core.review.review_flow_state import review_decision
from teatree.core.review.verdict_findings_publish import retry_owed_blockers
from teatree.loop.review_done_reactions import REVIEW_ACK_WINDOW_HOURS, emit_review_done_reactions
from teatree.loop.scanners.base import ScanSignal
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models import Task, Ticket

logger = logging.getLogger(__name__)

_RECEIPT_WINDOW = dt.timedelta(hours=1)


@dataclass(slots=True)
class ReviewDoneAckScanner:
    """React review-DONE on the Slack request message of every freshly-reviewed MR.

    ``overlay_name`` scopes the walk so one overlay does not ack a sibling's
    MRs. ``max_age_hours`` bounds it to recent reviews — the window is what
    keeps first enablement from re-reacting across every historical review.
    """

    messaging: MessagingBackend
    overlay_name: str = ""
    max_age_hours: int = REVIEW_ACK_WINDOW_HOURS
    colleague_action: ClassVar[str] = REVIEW_DONE_REACTION
    name: str = field(default="review_done_ack", init=False)

    def scan(self) -> list[ScanSignal]:
        return [signal for ticket in self._recently_reviewed_tickets() if (signal := self._ack(ticket)) is not None]

    def _recently_reviewed_tickets(self) -> list["Ticket"]:
        """Reviewer-role tickets whose review completed inside the recency window."""
        from django.apps import apps

        ticket_model = cast("type[Ticket]", apps.get_model("core", "Ticket"))
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        cutoff: dt.datetime = timezone.now() - dt.timedelta(hours=self.max_age_hours)
        candidates = ticket_model.objects.filter(
            role="reviewer",
            state=ticket_model.State.REVIEW_DELIVERED,
            tasks__phase="reviewing",
            tasks__status=task_model.Status.COMPLETED,
            tasks__created_at__gte=cutoff,
        ).exclude(issue_url="")
        if self.overlay_name:
            candidates = candidates.filter(overlay=self.overlay_name)
        return list(candidates.order_by("pk").distinct())

    def _ack(self, ticket: "Ticket") -> ScanSignal | None:
        url = ticket.issue_url
        ref = pr_ref_from_url(url)
        if ref is None:
            return None
        receipt = _delivered_within_receipt_window(ticket)
        try:
            _post_owed(ticket)
            posted = emit_review_done_reactions(
                slug=ref.slug,
                pr_id=ref.pr_id,
                messaging=self.messaging,
                receipt=receipt,
            )
        except ForgeHeadUnreadableError as unreadable:
            logger.info("ReviewDoneAckScanner: %s is left alone: %s", url, unreadable)
            return None
        except Exception:
            logger.exception("ReviewDoneAckScanner failed to ack %s", url)
            return None
        if not posted:
            return None
        if not receipt:
            logger.info("ReviewDoneAckScanner: reacted without an owner receipt on the earlier review of %s", url)
        return ScanSignal(
            kind="review_done_ack.reacted",
            summary=f"Reacted {' '.join(f':{emoji}:' for emoji in posted)} on the review broadcast for {url}",
            payload={"mr_url": url, "emojis": list(posted), "overlay": self.overlay_name},
        )


def _post_owed(ticket: "Ticket") -> None:
    """Post again what the review still owes at the head: its blockers when the flow says so, and its nits."""
    from teatree.core.review.nit_retry import retry_owed_nits, review_nit_points

    url = ticket.issue_url
    if (ref := pr_ref_from_url(url)) is None:
        return
    decision = review_decision(url)
    if decision.state is ReviewState.MERGED_OR_CLOSED:
        return
    head_sha = read_forge_head(url).head_sha
    if decision.gitlab is GitLabAction.POST_BLOCKERS:
        retry_owed_blockers(ticket, slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha)
    try:
        retry_owed_nits(ticket, head_sha, review_nit_points(ticket, head_sha))
    except Exception:
        # The nits never hold back the review-done reaction; they wait for the next pass.
        logger.info("ReviewDoneAckScanner: the nits owed on %s wait for the next pass", url, exc_info=True)


def _delivered_within_receipt_window(ticket: "Ticket") -> bool:
    since = timezone.now() - _RECEIPT_WINDOW
    return ticket.transitions.filter(to_state=ticket.State.REVIEW_DELIVERED, created_at__gte=since).exists()
