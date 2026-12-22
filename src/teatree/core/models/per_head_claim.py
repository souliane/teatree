"""The state machine every per-head review claim shares: one claim per ``(slug, pr_id, head_sha)``."""

import datetime as dt
from typing import ClassVar

from django.db import models
from django.utils import timezone

from teatree.core.modelkit.expiring_claim import acquirable_q, release_head_claim, retire_head_claim
from teatree.core.models.mr_review_lock import DEFAULT_LOCK_TTL

#: How long an armed review may hold its claim before the head is re-armable.
#: Equal to the review lock's TTL on purpose: the dispatch and the lock are
#: claimed together and must expire together, or the re-arm would be refused by
#: a lock that is still nominally held.
DEFAULT_DISPATCH_TTL: dt.timedelta = DEFAULT_LOCK_TTL

#: How many times one head may be armed before the claim is left saturated. A
#: review that dies three times is not going to succeed on the fourth; re-arming
#: forever would burn the agent lane on a PR that needs a human. Saturation is
#: surfaced by ``t3 doctor check`` rather than left silent.
MAX_DISPATCH_ATTEMPTS = 3


class PerHeadClaim(models.Model):
    """The state machine every per-head review claim shares.

    One claim per ``(slug, pr_id, head_sha)``, taken before the side effect, re-armed once its ``deadline`` has
    passed, spent by a verdict. A concrete claim adds its own ``slug`` (the lengths differ), its unique constraint
    and what it arms; a claim with other states redefines ``State`` and ``state``.
    """

    class State(models.TextChoices):
        DISPATCHED = "dispatched", "Dispatched"
        UNVERIFIED = "unverified", "Unverified"
        RESOLVED = "resolved", "Resolved"
        REFUSED = "refused", "Refused"

    #: In-flight: acquirable again only once ``deadline`` has passed.
    _ACTIVE_STATES: ClassVar[frozenset[str]] = frozenset({State.DISPATCHED})
    #: Empty apart from UNVERIFIED: a terminal per-head claim stays terminal. RESOLVED means a verdict already
    #: covers that exact tree, REFUSED that a verdict for it is structurally unrecordable and a human has been
    #: paged; both are escaped by a new head.
    _ACQUIRABLE_STATES: ClassVar[frozenset[str]] = frozenset({State.UNVERIFIED})

    pr_id = models.IntegerField()
    head_sha = models.CharField(max_length=64)
    overlay = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=32, choices=State.choices, default=State.DISPATCHED)
    deadline = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=1)
    dispatched_at = models.DateTimeField(default=timezone.now)

    class Meta:
        abstract = True
        ordering: ClassVar = ["-dispatched_at"]

    @classmethod
    def saturated(cls, *, at: "dt.datetime | None" = None) -> models.QuerySet:
        """Claims that spent their whole retry budget and still hold no verdict.

        The visible end of the bounded retry: every attempt was armed and none
        produced a verdict, so nothing will re-arm this head and it needs a
        human. Surfaced by the doctor's reconciliation ledger.

        Precisely :meth:`_reclaim`'s claim test with the budget inverted, over
        the same :func:`acquirable_q` predicate: a saturated claim is one the
        reclaim would take but for its exhausted ``attempts``. Spelling the
        state/deadline half inline here instead would let "will not re-arm"
        drift from "would re-arm", which is the whole point of the shared rule.
        """
        now = at or timezone.now()
        return cls.objects.filter(
            acquirable_q(always_acquirable=cls._ACQUIRABLE_STATES, active=cls._ACTIVE_STATES, now=now),
            attempts__gte=MAX_DISPATCH_ATTEMPTS,
        )

    @classmethod
    def mark_resolved(cls, *, slug: str, pr_id: int, head_sha: str) -> bool:
        """Terminal: a verdict landed for this exact head, so the claim is spent.

        Returns ``True`` iff a row transitioned. Called when a
        :class:`~teatree.core.models.review_verdict.ReviewVerdict` is recorded —
        merge_safe or hold, either way the review concluded. Resolving an
        unclaimed head is a legitimate no-op, never an error.
        """
        return retire_head_claim(
            cls.objects.filter(state__in=cls._ACTIVE_STATES | {cls.State.UNVERIFIED}),
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            to_state=cls.State.RESOLVED,
        )

    @classmethod
    def mark_unverified(cls, *, slug: str, pr_id: int, head_sha: str) -> bool:
        return release_head_claim(
            cls.objects.filter(state__in=cls._ACTIVE_STATES),
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            to_state=cls.State.UNVERIFIED,
        )

    @classmethod
    def mark_refused(cls, *, slug: str, pr_id: int, head_sha: str) -> bool:
        """Terminal for a head whose retry budget ran out on an unrecordable verdict.

        Returns ``True`` iff a row transitioned. Called when the recorder refuses a returned
        verdict with a
        :class:`~teatree.core.models.checks_admission.ChecksContradictionError`. Unlike
        :meth:`mark_resolved` this asserts NO verdict — it renames an already-spent claim
        from "the retries ran out" to "the last reviewer contradicted its own checks
        report", which is the difference between a cause the owner can act on and a count.

        Latches ONLY at :data:`MAX_DISPATCH_ATTEMPTS`, never on the first refusal, and that
        bound is the whole safety property. The contradiction is between two fields
        one reviewer wrote in one envelope, not a fact about the tree: a
        later review often records a verdict at that SAME head, and latching early would
        spend that recovery. At the bound there is nothing left
        to spend — :meth:`_reclaim` already refuses — so the latch takes nothing away.

        Frees NO :class:`~teatree.core.models.mr_review_lock.MRReviewLock`, deliberately and
        unlike :meth:`ReviewVerdict.record`. A recorded verdict releases the lock because a
        merge guard is about to consume it and a held lock would block the merge that verdict
        just authorised. A refusal authorises nothing, so releasing would only remove a guard
        while some other reviewer may still be running against this MR; the lock's own
        ``deadline`` and ``reconcile_stale`` handle a holder that never came back.
        """
        return retire_head_claim(
            cls.objects.filter(state__in=cls._ACTIVE_STATES, attempts__gte=MAX_DISPATCH_ATTEMPTS),
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            to_state=cls.State.REFUSED,
        )

    @classmethod
    def _reclaim(cls, row: "PerHeadClaim", *, now: dt.datetime) -> bool:
        """Compare-and-set an EXPIRED, unresolved claim back to dispatched. True iff re-armed.

        The same shape :meth:`MRReviewLock.acquire` uses, over the shared
        :func:`acquirable_q` predicate: a single conditional ``UPDATE`` is the
        atomic claim, so two concurrent ticks racing the same stranded head
        cannot both arm a reviewer. The retry budget is part of the condition
        rather than a separate read, so exhausting it is the same atomic step.
        """
        return bool(
            cls.objects.filter(pk=row.pk)
            .filter(
                acquirable_q(
                    always_acquirable=cls._ACQUIRABLE_STATES,
                    active=cls._ACTIVE_STATES,
                    now=now,
                )
            )
            .filter(attempts__lt=MAX_DISPATCH_ATTEMPTS)
            .update(
                state=cls.State.DISPATCHED,
                deadline=now + DEFAULT_DISPATCH_TTL,
                attempts=models.F("attempts") + 1,
                resolved_at=None,
            )
        )
