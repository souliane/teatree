"""Idempotency ledger for red-MR auto-fix dispatches.

When a ``my_pr.failed`` or ``my_pr.conflicted`` signal is dispatched to the
``t3:debug`` agent the loop records a :class:`RedMrFixAttempt` row keyed on
``(pr_url, head_sha, kind)``. Re-ticking on the same head must not re-dispatch —
the row is the gate the dispatcher / scanner consults before emitting a new agent
action.
"""

from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone

_MAX_REVIEW_HEAD_LENGTH = 64


class RedMrFixAttempt(models.Model):
    """One auto-fix dispatch attempt for a merge request's head SHA.

    The unique key ``(pr_url, head_sha, kind)`` deduplicates re-ticks: a second
    tick on the same head returns the existing row and the dispatcher skips the
    agent invocation. When the PR moves to a new head (force-push, new commit) a
    fresh row records the new attempt — the agent runs again only on genuinely
    new breakage.

    ``kind`` separates the ways a merge request can fail to be mergeable as it
    stands, because they are independent conditions with independent remedies: CI
    can be red on a head that merges cleanly, a head can conflict with main while
    CI is green, and a green conflict-free head can still carry a review finding
    nobody has implemented. One ledger keyed on the triple keeps any one of those
    fixes from consuming another's slot while all share the head-scoped dedupe.
    """

    class Kind(models.TextChoices):
        CI_RED = "ci_red", "CI red"
        MERGE_CONFLICT = "merge_conflict", "Merge conflict"
        REVIEW_FINDINGS = "review_findings", "Review findings"
        TEXT_CHECK = "text_check", "Merge request text check"

    #: The row holding a merge request's newest claimed review note; it claims no round.
    ACTIVITY_CURSOR: ClassVar[str] = "<review-activity>"

    pr_url = models.URLField(max_length=512)
    head_sha = models.CharField(max_length=82)
    kind = models.CharField(max_length=32, choices=Kind.choices, default=Kind.CI_RED)
    overlay = models.CharField(max_length=64, blank=True, default="")
    dispatched_at = models.DateTimeField(default=timezone.now)
    worktree_hint = models.CharField(max_length=512, blank=True, default="")

    class Meta:
        db_table = "teatree_red_mr_fix_attempt"
        ordering: ClassVar = ["-dispatched_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["pr_url", "head_sha", "kind"],
                name="uniq_redmrfix_url_sha_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"red-mr-fix<{self.pk}:{self.kind}:{self.pr_url}@{self.head_sha[:8]}>"

    @property
    def review_head_sha(self) -> str:
        if self.head_sha == self.ACTIVITY_CURSOR:
            return ""
        return self.head_sha[18:] if self.head_sha.startswith("~") else self.head_sha

    @classmethod
    def claim(
        cls,
        *,
        pr_url: str,
        head_sha: str,
        kind: "str | RedMrFixAttempt.Kind" = Kind.CI_RED,
        overlay: str = "",
        worktree_hint: str = "",
    ) -> "RedMrFixAttempt | None":
        """Insert a row idempotently; return the new row or ``None`` on dup.

        ``None`` means "already dispatched for this ``(pr_url, head_sha, kind)``
        on a previous tick — do not re-dispatch."
        """
        if not pr_url or not head_sha:
            return None
        row, created = cls.objects.get_or_create(
            pr_url=pr_url,
            head_sha=head_sha,
            kind=kind,
            defaults={"overlay": overlay, "worktree_hint": worktree_hint},
        )
        return row if created else None

    @classmethod
    def claimed_at(cls, pr_url: str, head_sha: str) -> "models.QuerySet[RedMrFixAttempt]":
        """The fixes claimed at *head_sha* of *pr_url*, a colleague's review-activity claim on that head included."""
        activity = models.Q(head_sha__startswith="~", head_sha__endswith=f":{head_sha}")
        return cls.objects.filter(models.Q(head_sha=head_sha) | activity, pr_url=pr_url)

    @classmethod
    def review_rounds(cls, pr_url: str) -> "models.QuerySet[RedMrFixAttempt]":
        return cls.objects.filter(pr_url=pr_url, kind=cls.Kind.REVIEW_FINDINGS).exclude(head_sha=cls.ACTIVITY_CURSOR)

    @classmethod
    def claim_activity(
        cls,
        *,
        pr_url: str,
        head_sha: str,
        note_id: int,
        overlay: str = "",
        worktree_hint: str = "",
    ) -> "RedMrFixAttempt | None":
        if not pr_url or not head_sha or note_id <= 0 or note_id >= 1 << 63 or len(head_sha) > _MAX_REVIEW_HEAD_LENGTH:
            return None
        with transaction.atomic():
            cursor, _ = cls.objects.get_or_create(
                pr_url=pr_url,
                head_sha=cls.ACTIVITY_CURSOR,
                kind=cls.Kind.REVIEW_FINDINGS,
            )
            cls.objects.select_for_update().get(pk=cursor.pk)
            latest = (
                cls.objects.filter(pr_url=pr_url, kind=cls.Kind.REVIEW_FINDINGS, head_sha__startswith="~")
                .order_by("-head_sha")
                .first()
            )
            if latest is not None and note_id <= int(latest.head_sha[1:17], 16):
                return None
            return cls.objects.create(
                pr_url=pr_url,
                head_sha=f"~{note_id:016x}:{head_sha}",
                kind=cls.Kind.REVIEW_FINDINGS,
                overlay=overlay,
                worktree_hint=worktree_hint,
            )
