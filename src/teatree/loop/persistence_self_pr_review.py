"""Persistence handler for the Claude self-PR review dispatch.

Split out of :mod:`teatree.loop.persistence` to keep that hub under the
module-health LOC cap. A self-authored PR is routed to the ``t3:reviewer``
sub-agent (a ``reviewing``-phase Task) with per-SHA :class:`SelfPrReviewClaim` idempotency, so the
unconditional scanner emit dedups per head SHA instead of flooding the queue. The marker rides
the SAME atomic block that creates the Task — a dropped persist rolls it back and
the next tick retries; a force-push (new head SHA) re-fires the review, a merge of main
that leaves the patch unchanged does not (:mod:`teatree.loop.scanners.head_lineage`).

Imports the shared ticket/task helpers from :mod:`teatree.loop.persistence` at
top level; that hub imports this module only lazily (inside ``_handle_reviewer``),
so there is no import cycle.
"""

import logging

from django.db import transaction

from teatree.auto_tickets import AutoSource
from teatree.core.factory.phase_task_mint import create_phase_task, has_open_task
from teatree.core.models import Task, Ticket
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim
from teatree.core.models.ticket_review_admission import class_as_our_merge_request
from teatree.core.review.approved_head import approver_when_readable
from teatree.core.review.review_arming import report_exhausted_review_rounds
from teatree.loop.dispatch import DispatchAction
from teatree.loop.persistence import get_or_create_ticket
from teatree.loop.persistence_overlay import owning_overlay
from teatree.loop.scanners.head_lineage import review_head_is_carried

logger = logging.getLogger(__name__)


def handle_self_pr_review(action: DispatchAction) -> Task | None:
    """Self-authored PR → reviewer ticket + Claude ``reviewing`` task, per-SHA deduped."""
    payload = action.payload
    pr_url = str(payload.get("pr_url") or payload.get("url") or "")
    slug = str(payload.get("slug") or "")
    pr_id = payload.get("pr_id")
    head_sha = str(payload.get("head_sha") or "")
    if not pr_url or not slug or not isinstance(pr_id, int) or not head_sha:
        logger.debug("Skipping self-PR review action with incomplete payload: %r", action.detail)
        return None
    variant = str(payload.get("variant") or "claude:review")
    if review_head_is_carried(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url, variant=variant):
        return None
    if report_exhausted_review_rounds(slug=slug, pr_id=pr_id, pr_url=pr_url, head_sha=head_sha) or _approved(
        pr_url, head_sha
    ):
        return None
    overlay = str(payload.get("overlay") or "")
    with transaction.atomic():
        ticket, _created = get_or_create_ticket(
            pr_url,
            role=Ticket.Role.REVIEWER,
            overlay=owning_overlay(pr_url, overlay),
            source=AutoSource.OWN_MR,
            extra={"self_pr_review_variant": variant},
        )
        if ticket.role != Ticket.Role.REVIEWER or has_open_task(ticket, phase="reviewing"):
            return None
        marker = SelfPrReviewClaim.claim(
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            overlay=overlay,
            variant=variant,
        )
        if marker is None:
            return None
        class_as_our_merge_request(ticket)
        ticket.rearm_review_at(head_sha)
        task = create_phase_task(
            ticket,
            phase="reviewing",
            agent_id="reviewer",
            reason=f"Auto-scheduled self-PR review ({variant}) — {pr_url}",
        )
        marker.task = task
        marker.save(update_fields=["task"])
        return task


def _approved(pr_url: str, head_sha: str) -> bool:
    """A colleague's approval of the head stands for its review: the factory reviews it no further."""
    if approver := approver_when_readable(pr_url, head_sha):
        logger.info("self-PR review of %s at %s skipped: %s approved that head", pr_url, head_sha[:8], approver)
    return bool(approver)


__all__ = ["handle_self_pr_review"]
