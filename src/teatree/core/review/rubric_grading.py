"""The grading review that grades a ticket's acceptance rubric at one PR head, queued once per head and criterion set.

Only a reviewing task's ``rubric_grades`` grade acceptance criteria, and a ticket past the reviewing phase keeps
such a task only when its reason starts with :data:`RUBRIC_GRADING_MARKER`; the PR sweep and the merge refusal
both queue it here, so the marker and the dedupe have one home.
"""

import logging
from dataclasses import dataclass
from hashlib import sha256

from django.db import transaction

from teatree.config import OverlayEntry
from teatree.core.factory.task_relevance import RUBRIC_GRADING_MARKER
from teatree.core.models import PullRequest, Rubric, RubricCriterion, Task, Ticket
from teatree.core.models.auto_review_dispatch import build_review_contract
from teatree.core.review.live_description import live_description_at
from teatree.core.review.rubric_regrade import (
    acknowledge_causes,
    changed_causes,
    description_hash_of,
    has_failed_rows,
    observe_failed_rows,
    reads_the_description,
    regrade_cause,
)
from teatree.utils.pr_ref import PrRef

logger = logging.getLogger(__name__)

GRADING_PHASE = "reviewing"


def needs_grading_at(rubric: Rubric, head_sha: str, *, description_hash: str = "") -> bool:
    """Whether *rubric* is short of a full PASS at *head_sha*; a recorded FAIL waits for its cause to change."""
    criteria = rubric.criteria_at_head(list(rubric.criteria.all()), head_sha)
    if criteria is not None and any(criterion.status == RubricCriterion.Status.FAIL for criterion in criteria):
        return bool(changed_causes(rubric, head_sha, description_hash=description_hash))
    return not rubric.is_fully_passed_at(head_sha)


def grading_marker(rubric: Rubric, *, slug: str, pr_id: int, head_sha: str, cause: str = "") -> str:
    hashes = ":".join(f"{criterion.pk}:{criterion.text_hash}" for criterion in rubric.criteria.all())
    if cause:
        hashes += f"|{cause}"
    signature = sha256(hashes.encode()).hexdigest()[:16]
    return f"{RUBRIC_GRADING_MARKER}{slug.casefold()}#{pr_id}@{head_sha}:{signature}"


def grading_reason(ticket: Ticket, *, marker: str, contract: str) -> str:
    """The grading review's execution reason: *marker* first, then the cold-review *contract* and the rubric ask."""
    return (
        f"{marker}\n{contract} "
        f"Read the rubric with `{OverlayEntry.t3_command(ticket.overlay, f'ticket rubric-show {ticket.pk}')}` "
        "and return rubric_grades "
        f"for EVERY criterion, including its ordinal, text_hash, status and test evidence rationale. "
        f"The existing verdict does not grade the acceptance criteria; verify them at the reviewed SHA."
    )


@dataclass(frozen=True, slots=True)
class GradedHead:
    """One PR head a grading review is queued at, with the description digest a description row's cause reads."""

    slug: str
    pr_id: int
    head_sha: str
    pr_url: str
    description_hash: str = ""
    loop_duty: str = ""


def queue_grading_review(ticket: Ticket, *, slug: str, pr_id: int, head_sha: str, pr_url: str) -> bool:
    """Queue the grading review for *ticket* at *head_sha*; ``False`` when none is due or one is open or recorded."""
    return queue_head_grading(ticket, GradedHead(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url))


def queue_head_grading(ticket: Ticket, head: GradedHead) -> bool:
    slug, pr_id, head_sha, pr_url, description_hash = (
        head.slug,
        head.pr_id,
        head.head_sha,
        head.pr_url,
        head.description_hash,
    )
    if ticket.role == Ticket.Role.REVIEWER:
        return False
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        rubric = Rubric.objects.active_for_ticket(ticket)
        if (
            rubric is None
            or not rubric.criteria.exists()
            or not needs_grading_at(rubric, head_sha, description_hash=description_hash)
        ):
            return False
        cause = regrade_cause(rubric, head_sha, description_hash=description_hash)
        marker = grading_marker(rubric, slug=slug, pr_id=pr_id, head_sha=head_sha, cause=cause)
        reviewing = ticket.tasks.filter(phase=GRADING_PHASE)
        if (
            reviewing.filter(status__in=Task.Status.active()).exists()
            or reviewing.filter(execution_reason__startswith=marker + "\n").exists()
        ):
            return False
        from teatree.core.models.task_enqueue import enqueue_phase_task_or_skip

        contract = build_review_contract(slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=pr_url)
        reason = grading_reason(ticket, marker=marker, contract=contract)
        queued = enqueue_phase_task_or_skip(
            ticket=ticket, phase=GRADING_PHASE, reason=reason, agent_id="rubric-recovery", loop_duty=head.loop_duty
        )
        if queued is None:
            return False
        acknowledge_causes(rubric, head_sha, description_hash=description_hash)
        return True


def queue_grading_review_after_refusal(ticket: Ticket, *, slug: str, pr_id: int, head_sha: str) -> None:
    """Queue the grading review a merge refusal on *ticket*'s rubric calls for; never hides the refusal."""
    recorded = PullRequest.objects.for_pr(slug=slug, pr_id=pr_id).order_by("-id").values_list("url", flat=True).first()
    try:
        queue_grading_review(ticket, slug=slug, pr_id=pr_id, head_sha=head_sha, pr_url=recorded or f"{slug}!{pr_id}")
    except Exception:
        logger.exception("could not queue the rubric grading review of %s#%s at %s", slug, pr_id, head_sha[:12])


def regrade_failed_rows(ticket: Ticket, *, ref: PrRef, head_sha: str, pr_url: str, loop_duty: str = "") -> bool:
    """Queue the regrade a failed row is owed because its cause changed; ``False`` while every cause is unchanged."""
    rubric = Rubric.objects.active_for_ticket(ticket)
    if ticket.role == Ticket.Role.REVIEWER or rubric is None or not has_failed_rows(rubric, head_sha):
        return False
    description = (
        description_hash_of(live_description_at(slug=ref.slug, pr_id=ref.pr_id, host_kind=ref.host_kind))
        if reads_the_description(rubric, head_sha)
        else ""
    )
    observe_failed_rows(rubric, head_sha, description_hash=description)
    return queue_head_grading(
        ticket,
        GradedHead(
            slug=ref.slug,
            pr_id=ref.pr_id,
            head_sha=head_sha,
            pr_url=pr_url,
            description_hash=description,
            loop_duty=loop_duty,
        ),
    )
