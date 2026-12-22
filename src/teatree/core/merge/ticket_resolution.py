"""Resolve the ticket a PR/MR belongs to — the one answer every merge-time gate reads.

A merge-time gate whose subject is recorded on the TICKET (merge quality, the
anti-vacuity attestation, the rubric done-gate) holds only a ``(slug, pr_id)`` pair at
the chokepoint, so each needs the same PR→ticket lookup. Keeping that lookup in one leaf
— dependent on ``core.models`` alone — is what lets every caller import it at module
level.
"""

from typing import TYPE_CHECKING

from teatree.core.models import MergeClear, PullRequest, ReviewVerdict, Ticket
from teatree.core.models.plan_artifact import resolve_gated_ticket
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.ticket_review_admission import reviewer_tickets

if TYPE_CHECKING:
    from teatree.core.models import Task


__all__ = ["gated_ticket_for_review_task", "related_gated_tickets", "resolve_gated_ticket"]


def related_gated_tickets(*, slug: str, pr_id: int) -> tuple[Ticket, ...]:
    """Ticket handles positively tied to one PR identity, owning ticket first."""
    owner = resolve_gated_ticket(slug=slug, pr_id=pr_id)
    ids = [owner.pk] if owner is not None else []
    ids.extend(
        PullRequest.objects.filter(repo__iexact=slug, iid=str(pr_id), ticket__isnull=False).values_list(
            "ticket_id", flat=True
        )
    )
    ids.extend(
        MergeClear.objects.filter(slug__iexact=slug, pr_id=pr_id, ticket__isnull=False).values_list(
            "ticket_id", flat=True
        )
    )
    ids.extend(
        ReviewVerdict.objects.for_pr(slug, pr_id).exclude(ticket__isnull=True).values_list("ticket_id", flat=True)
    )
    ids.extend(ticket.pk for ticket in reviewer_tickets(slug=slug, pr_id=pr_id))
    unique_ids = list(dict.fromkeys(ids))
    found = Ticket.objects.in_bulk(unique_ids)
    return tuple(found[pk] for pk in unique_ids if pk in found)


def gated_ticket_for_review_task(task: "Task") -> "Ticket | None":
    """The ticket whose merge *task*'s review gates, or ``None`` when it gates none.

    A reviewing task's own ``task.ticket`` is a REVIEWER-ROLE row keyed by the PR url,
    not the ticket the PR delivers — so the rubric a reviewer must grade is never
    reachable from it. Resolving through the PR identity instead means the recorder
    writes under exactly the key :func:`resolve_gated_ticket` reads at merge time, and
    a grade can never land on a ticket the gate does not consult.
    """
    target = review_target_for_task(task)
    if target is None:
        return None
    return resolve_gated_ticket(slug=target.slug, pr_id=target.pr_id)
