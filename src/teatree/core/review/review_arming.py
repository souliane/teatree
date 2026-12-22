"""Arming a cold review of one of our own merge requests: the one path every arm shares, and the round cap it asks.

An arm opens the merge request's review ticket only where the instance opens one for that source or a ticket
already owns it, stops once the owning ticket's recorded passes spent the cap, and classes the review as our own.
"""

from dataclasses import dataclass
from datetime import datetime

from django.db import DatabaseError
from django.db.models import Q

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core.intake.named_row import row_is_named
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.finding_standard import is_blocking
from teatree.core.models.head_carry_over import HeadCarryOver
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.round_metric import RoundMetric
from teatree.core.models.ticket_review_admission import class_as_our_merge_request
from teatree.core.models.ticket_status import taken_as_ours_at
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind

MAX_REVIEW_ROUNDS = 3


@dataclass(frozen=True, slots=True)
class _ReviewRounds:
    """The passes a ticket's review spent: each judged head once, plus each hold that repeats a held finding there."""

    heads: tuple[str, ...]
    repeated_holds: int = 0
    taken_at: datetime | None = None

    @property
    def spent(self) -> int:
        return len(self.heads) + self.repeated_holds

    def refuses(self, head_sha: str) -> bool:
        if self.spent < MAX_REVIEW_ROUNDS:
            return False
        return bool(self.repeated_holds) or head_sha not in self.heads

    def describe(self) -> str:
        repeats = f", {self.repeated_holds} repeated hold(s) on a finding already held" if self.repeated_holds else ""
        return f"{self.spent} recorded passes ({', '.join(self.heads)}{repeats})"


def _repeated_holds(verdicts: list[ReviewVerdict]) -> int:
    # On one unchanged commit a blocker in a file an earlier hold already held is that finding again, however worded.
    held: dict[str, set[str]] = {}
    repeats = 0
    for row in verdicts:
        if row.verdict != ReviewVerdict.Verdict.HOLD:
            continue
        files = {finding.file.strip() for finding in row.structured_findings if is_blocking(finding)} - {""}
        earlier = held.setdefault(row.reviewed_sha, set())
        repeats += bool(files & earlier)
        earlier |= files
    return repeats


def _counted_review_rounds(ticket: Ticket, *, slug: str, pr_id: int) -> _ReviewRounds:
    taken = taken_as_ours_at(ticket)
    since = Q() if taken is None else Q(recorded_at__gt=taken)
    verdicts = list(
        ReviewVerdict.objects.filter(Q(ticket=ticket) | Q(ticket__isnull=True, slug__iexact=slug, pr_id=pr_id))
        .filter(since)
        .exclude(verdict=ReviewVerdict.Verdict.UNVERIFIED)
        .order_by("recorded_at", "pk")
    )
    carried = {
        (row.slug.casefold(), row.pr_id, row.to_head)
        for row in HeadCarryOver.objects.filter(to_head__in=[row.reviewed_sha for row in verdicts])
        if row.reviewed_by_carry
    }
    measured = (
        RoundMetric.objects.filter(since, ticket=ticket, kind=RoundMetric.Kind.REVIEW)
        .exclude(outcome__in=("", "venue_limit", "unverified", "reused"))
        .values_list("subject", flat=True)
    )
    direct_carries = (ticket.extra or {}).get("review_carried_heads") or {}
    counted = [
        row
        for row in verdicts
        if (row.slug.casefold(), row.pr_id, row.reviewed_sha) not in carried and row.reviewed_sha not in direct_carries
    ]
    heads = tuple(dict.fromkeys((*(row.reviewed_sha for row in counted), *measured)))
    return _ReviewRounds(heads=heads, repeated_holds=_repeated_holds(counted), taken_at=taken)


def report_exhausted_review_rounds(*, slug: str, pr_id: int, pr_url: str, head_sha: str) -> bool:
    """True once the ticket's recorded passes spent the cap; the owner is told once per ticket and PR."""
    try:
        ticket = PullRequest.objects.owning_ticket(slug=slug, pr_id=pr_id, pr_url=pr_url)
    except DatabaseError:
        return False
    if ticket is None:
        return False
    rounds = _counted_review_rounds(ticket, slug=slug, pr_id=pr_id)
    if not rounds.refuses(head_sha):
        return False
    since_taken = "" if rounds.taken_at is None else f":{rounds.taken_at.isoformat()}"
    notify_user(
        f"Review limit reached for {ticket.issue_url or ticket.pk} and {pr_url} at {head_sha[:8]}: "
        f"{rounds.describe()}. Review the findings before another dispatch.",
        kind=NotifyKind.INFO,
        idempotency_key=f"review_rounds_exhausted:{ticket.pk}:{pr_id}{since_taken}",
        audience=NotifyAudience.ADMIN_ESCALATION,
    )
    return True


@dataclass(frozen=True, slots=True)
class ReviewArm:
    """One merge request head to arm a review of, and whether the merge request is ours or a listed bot's."""

    slug: str
    pr_id: int
    head_sha: str
    pr_url: str
    overlay: str
    own_merge_request: bool = True


def arm_review(arm: ReviewArm) -> AutoReviewDispatch | None:
    """Arm the cold review of *arm*'s head on its merge request; ``None`` when it is not armed."""
    source = AutoSource.OWN_MR if arm.own_merge_request else AutoSource.RENOVATE
    if not can_auto_create(source) and not row_is_named(arm.pr_url or f"{arm.slug}#{arm.pr_id}"):
        return None
    if report_exhausted_review_rounds(slug=arm.slug, pr_id=arm.pr_id, pr_url=arm.pr_url, head_sha=arm.head_sha):
        return None
    if arm.own_merge_request:
        class_as_our_merge_request(
            AutoReviewDispatch.reviewer_ticket(slug=arm.slug, pr_id=arm.pr_id, pr_url=arm.pr_url, overlay=arm.overlay)
        )
    return AutoReviewDispatch.enqueue(
        slug=arm.slug, pr_id=arm.pr_id, head_sha=arm.head_sha, pr_url=arm.pr_url, overlay=arm.overlay
    )
