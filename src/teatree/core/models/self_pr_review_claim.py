"""Expiry-acquirable claim for self-PR review dispatch.

When the self-PR review scanner dispatches a review
for a newly-pushed PR head SHA, persistence claims one :class:`SelfPrReviewClaim`
row keyed on ``(slug, pr_id, head_sha)`` in the same transaction that creates the
reviewer Task. Re-ticking on the same SHA returns no row and the dispatch is
skipped — the fleet-of-agents rule is enforced once per SHA, never on every tick.
A force-push (new SHA) claims a fresh row and re-fires the review.

The claim carries a ``deadline``, a terminal ``state`` and a bounded ``attempts`` count
— the shape :class:`~teatree.core.models.mr_review_lock.MRReviewLock` established and
the two dispatch ledgers took on. An expired, unresolved claim is re-armed, and a claim
that burns its whole retry budget is surfaced by the doctor's reconciliation ledger
rather than sitting silent.

``mark_resolved`` is the terminal, fired when a
:class:`~teatree.core.models.review_verdict.ReviewVerdict` lands for the head — the
same event that spends the sibling per-head claim, because it means the head really
was reviewed.

``mark_refused`` is the OTHER terminal, for a review whose verdict
contradicts its checks. A reviewer returns ``merge_safe`` over required
checks the same reviewer reported RED; recording is refused, nothing lands, the head keeps
no verdict, and ``claim`` re-arms it once the ``deadline`` lapses.

The latch fires only at :data:`MAX_DISPATCH_ATTEMPTS`, never on the first refusal. The
refusal compares two fields of ONE envelope and so describes that reviewer, not the tree:
a later review often records a verdict at the SAME head. Latching early buys back runs at the
price of those recoveries. At the bound the claim is spent either way, so the latch costs
nothing and adds the one thing saturation cannot say — WHY.

Neither this terminal nor its twin frees an
:class:`~teatree.core.models.mr_review_lock.MRReviewLock`. This path takes no lasting lock, and a
refusal — which records nothing a merge can consume — must not free a lock some OTHER,
still-running reviewer holds. A concluded ``ReviewVerdict`` releases it because a merge
guard is about to consume that verdict and a held lock would block the merge it just
authorised; a refusal authorises nothing, so taking the guard away would give nothing back.
"""

from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.core.modelkit.expiring_claim import live_claim_q
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.mr_review_lock import MRReviewLock
from teatree.core.models.per_head_claim import DEFAULT_DISPATCH_TTL, PerHeadClaim


class SelfPrReviewClaim(PerHeadClaim):
    """One self-PR review dispatch claim for a PR head SHA."""

    slug = models.CharField(max_length=128)
    variant = models.CharField(max_length=64, blank=True, default="")
    task = models.ForeignKey(
        "core.Task", on_delete=models.SET_NULL, null=True, blank=True, related_name="self_pr_review_claims"
    )

    class Meta(PerHeadClaim.Meta):
        # The names the table and constraint were created under: renaming either is a schema change.
        db_table = "teatree_codex_review_marker"
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["slug", "pr_id", "head_sha"],
                name="uniq_codexreviewmarker_slug_pr_sha",
            ),
        ]

    def __str__(self) -> str:
        return f"self-pr-review-claim<{self.pk}:{self.slug}#{self.pr_id}@{self.head_sha[:8]}>"

    @classmethod
    def claim(
        cls,
        *,
        slug: str,
        pr_id: int,
        head_sha: str,
        overlay: str = "",
        variant: str = "",
    ) -> "SelfPrReviewClaim | None":
        """Claim the head idempotently; return the row to dispatch on, or ``None``.

        ``None`` means "do not dispatch a review for this
        ``(slug, pr_id, head_sha)``" and covers three refusals: a LIVE claim (a
        review really is in flight), a RESOLVED one (a verdict already covers this
        exact tree), and a saturated one (:data:`MAX_DISPATCH_ATTEMPTS` reviews died
        — see :meth:`saturated`).

        A claim is taken on the first dispatch for the head, and re-taken when an
        existing claim EXPIRED without producing a verdict and has retry budget
        left: the dispatched review died, so the head is un-reviewed and must not
        stay un-dispatchable. The re-arm reclaims the existing row rather
        than inserting a second one, so the unique key still holds.
        """
        if not slug or not pr_id or not head_sha:
            return None
        now = timezone.now()
        with transaction.atomic():
            lock, _ = MRReviewLock.objects.select_for_update().get_or_create(slug=slug.strip(), pr_id=pr_id)
            MRReviewLock.objects.filter(pk=lock.pk).update(state=models.F("state"))
            if (
                AutoReviewDispatch.objects.filter(slug__iexact=slug, pr_id=pr_id, head_sha__iexact=head_sha)
                .filter(
                    models.Q(state=AutoReviewDispatch.State.RESOLVED)
                    | live_claim_q(active={AutoReviewDispatch.State.DISPATCHED}, now=now)
                )
                .exists()
            ):
                return None
            row, created = cls.objects.get_or_create(
                slug=slug,
                pr_id=pr_id,
                head_sha=head_sha,
                defaults={
                    "overlay": overlay,
                    "variant": variant,
                    "state": cls.State.DISPATCHED,
                    "deadline": now + DEFAULT_DISPATCH_TTL,
                    "attempts": 1,
                },
            )
            if created:
                return row
            if not cls._reclaim(row, now=now):
                return None
            row.refresh_from_db()
            return row
