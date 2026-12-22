"""A recorded review envelope's nits: demoted where a post would refuse them, kept for the author's own fix."""

import logging
from typing import TYPE_CHECKING, cast

from teatree.core.models import Task, Ticket
from teatree.core.review.mr_outcome import OutcomeRecord, PublicationState, outcome_record
from teatree.core.review.nit_lane import demote_unpostable_nits, review_nits
from teatree.core.review.nit_publish import (
    nit_publication_status,
    nit_retry_named,
    pr_url_for_nits,
    publish_review_nits_with_recovery,
)
from teatree.core.review.verdict_findings_publish import unpostable_blocker_refusal

if TYPE_CHECKING:
    from teatree.agents.result_schema import ReviewFinding, ReviewVerdictEnvelope
    from teatree.core.models.review_target import ReviewTarget
    from teatree.core.models.review_verdict import Finding

logger = logging.getLogger(__name__)


def _publication_url(task: Task, ticket: Ticket | None, target: "ReviewTarget") -> str:
    return target.pr_url or pr_url_for_nits(ticket or task.ticket, target.head_sha)


def with_postable_nits(
    envelope: "ReviewVerdictEnvelope", *, task: Task, ticket: Ticket | None, target: "ReviewTarget"
) -> "ReviewVerdictEnvelope":
    """*envelope* with each nit a post would refuse recorded as a note; the author's own review keeps every nit.

    The author's nits are fixed before the push, never posted, so a wording a post would refuse never lets one slip.
    """
    findings = envelope.get("findings")
    if task.ticket.role == Ticket.Role.AUTHOR or findings is None:
        return envelope
    checked = demote_unpostable_nits(findings, pr_url_of=lambda: _publication_url(task, ticket, target))
    return {**envelope, "findings": cast("list[ReviewFinding]", checked)}


def publish_nits_without_refusing(ticket: Ticket, target: "ReviewTarget", findings: "list[Finding]") -> OutcomeRecord:
    """Post the review's nits, never refusing the recording, and return what the server did."""
    if not review_nits(findings):
        return outcome_record(PublicationState.NONE, "the review has no nit")
    refusal = publish_review_nits_with_recovery(ticket, target.head_sha, findings, pr_url=target.pr_url or None)
    retry = nit_retry_named(ticket)
    if refusal:
        logger.warning("%s; %s", refusal, retry)
        return outcome_record(PublicationState.NOT_POSTED, f"{refusal}; {retry}")
    if nit_publication_status(ticket, target.head_sha) == "published":
        return outcome_record(PublicationState.POSTED)
    return outcome_record(PublicationState.NOT_POSTED, f"held or deferred; {retry}")


def review_comment_refusal(
    envelope: "ReviewVerdictEnvelope", *, task: Task, ticket: Ticket | None, target: "ReviewTarget"
) -> str:
    return unpostable_blocker_refusal(
        task.ticket,
        envelope.get("findings"),
        pr_url=_publication_url(task, ticket, target),
        publication_ticket=ticket,
    )
