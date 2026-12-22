"""Publish the findings, nits and approval of one recorded review."""

import logging
from collections.abc import Mapping
from typing import TypedDict

from teatree.agents.result_schema import AgentResultBlob
from teatree.agents.review_envelope_nits import publish_nits_without_refusing
from teatree.core.checking import build_pr_url
from teatree.core.models import Task, Ticket
from teatree.core.models.finding_standard import Finding
from teatree.core.models.review_target import ReviewTarget
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.review.mr_outcome import ApprovalState, OutcomeRecord, outcome_record, stamp
from teatree.core.review.verdict_findings_publish import publish_hold_findings

logger = logging.getLogger(__name__)


class ReviewPublication(TypedDict):
    verdict_id: int
    ticket_id: int
    host_kind: str
    pr_url: str


def publish_recorded_review(task: Task, result: AgentResultBlob, publication: ReviewPublication) -> None:
    recorded = ReviewVerdict.objects.get(pk=publication["verdict_id"])
    ticket = Ticket.objects.get(pk=publication["ticket_id"])
    target = ReviewTarget(
        slug=recorded.slug,
        pr_id=recorded.pr_id,
        head_sha=recorded.reviewed_sha,
        claim_head_sha=recorded.reviewed_sha,
        host_kind=publication["host_kind"],
        pr_url=publication["pr_url"],
    )
    findings = [Finding.from_dict(row) for row in recorded.findings]
    stamp(result, "findings", publish_hold_findings(ticket, recorded))
    stamp(result, "nits", publish_nits_without_refusing(ticket, target, findings))
    stamp(result, "approval", _approve_after_publication(task, target))


def _approve_after_publication(task: Task, target: ReviewTarget) -> OutcomeRecord:
    """What the server did about the owner's approval right after the review was recorded."""
    url = build_pr_url(slug=target.slug, pr_id=target.pr_id, code_host=target.host_kind)
    if not url:
        return outcome_record(ApprovalState.NOT_ATTEMPTED, "no merge request URL is known for this review")
    try:
        approve = get_overlay_for_ticket(task.ticket).approve_after_review
        answer = approve(task.ticket, url, target.head_sha) if approve is not None else None
    except Exception as failed:
        logger.exception(
            "approval after the review of %s#%s failed; the follow-up loop retries it", target.slug, target.pr_id
        )
        return outcome_record(ApprovalState.FAILED, f"{type(failed).__name__}: {failed}; the follow-up loop retries it")
    if approve is None:
        return outcome_record(ApprovalState.NOT_ATTEMPTED, "this instance approves nothing after a review")
    return _reported_approval(answer)


def _reported_approval(answer: object) -> OutcomeRecord:
    """The approval hook's answer; one naming no approval state is a failed step, never a state of its own."""
    if isinstance(answer, Mapping) and (state := ApprovalState.named(answer.get("state"))) is not None:
        return outcome_record(state, str(answer.get("reason") or ""))
    shown = f"state {answer.get('state')!r}" if isinstance(answer, Mapping) else type(answer).__name__
    why = f"the instance's approval step answered {shown}, which names no approval outcome"
    return outcome_record(ApprovalState.FAILED, f"{why}; the follow-up loop retries it")
