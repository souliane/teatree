"""Idempotency ledger for the sweep's unattended merge-update.

``PrSweepScanner`` merge-updates a PR whose required checks are red at a STALE base —
the branch is BEHIND its base, so the red verdict judged a base the fix may already have
landed on. Behind-ness is COMPUTED from the base and head commits (``Ref.compare``
behind-by), not read off ``mergeStateStatus``: that field names one highest-precedence
blocker, so a behind-AND-red PR reports ``BLOCKED``. ONE attempt per head SHA is the
bound the whole remedy rests on: a successful update mints a new head, so the next tick
judges a fresh verdict at the current base; a FAILED update (conflict, revoked
permission, API error) is never retried at the same head, so a genuinely broken PR can
never be update-looped.

The row is claimed BEFORE the API call, so a crash in the call window forfeits
that head rather than risking a second push. The caller degrades to the
``needs_branch_update`` flag whenever the claim is refused, so a forfeited head
is surfaced rather than dropped, and a new commit re-arms it.

Mirrors :class:`teatree.core.models.mergeable_notified.MergeableNotified`
(insert-once, keyed on a per-head unique constraint).
"""

from typing import ClassVar

from django.db import models
from django.utils import timezone

from teatree.utils import git
from teatree.utils.run import CommandFailedError
from teatree.utils.target_merge import BranchUpdate, fetch_target, merge_fetched_target
from teatree.utils.url_slug import pr_ref_from_url

__all__ = ["BranchUpdate", "BranchUpdateAttempt"]


def _commits_behind(repo: str, target: str) -> int | None:
    try:
        if not fetch_target(repo, target):
            return None
        return (
            None if git.status_porcelain_strict(repo=repo) else git.rev_count(repo=repo, range_spec=f"HEAD..{target}")
        )
    except CommandFailedError:
        return None


class BranchUpdateAttempt(models.Model):
    """One ``(slug, pr_id, head_sha)`` merge-update claim row."""

    overlay = models.CharField(max_length=64, blank=True, default="")
    slug = models.CharField(max_length=255)
    pr_id = models.IntegerField()
    head_sha = models.CharField(max_length=64)
    pr_url = models.URLField(max_length=512, blank=True, default="")
    attempted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_branch_update_attempt"
        ordering: ClassVar = ["-attempted_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["slug", "pr_id", "head_sha"],
                name="uniq_branch_update_attempt_slug_pr_head",
            ),
        ]

    def __str__(self) -> str:
        return f"branch-update-attempt<{self.pk}:{self.slug}#{self.pr_id}@{self.head_sha[:8]}>"

    @classmethod
    def claim(
        cls,
        *,
        slug: str,
        pr_id: int,
        head_sha: str,
        pr_url: str = "",
        overlay: str = "",
    ) -> "BranchUpdateAttempt | None":
        """Claim this head for one update; ``None`` when it is already claimed."""
        if not slug or not head_sha:
            return None
        row, created = cls.objects.get_or_create(
            slug=slug,
            pr_id=pr_id,
            head_sha=head_sha,
            defaults={"pr_url": pr_url, "overlay": overlay},
        )
        return row if created else None

    @classmethod
    def merge_target(cls, *, repo: str, branch: str, target: str, pr_url: str, head_sha: str) -> BranchUpdate:
        """A red merge request's checkout gets its target merged in once per forge head, by ``target_merge``.

        A conflict is aborted so the checkout stays as it was; the hunks go to the model task that resolves them.
        """
        ref = pr_ref_from_url(pr_url)
        at_the_forge_head = bool(head_sha) and git.check(
            repo=repo, args=["merge-base", "--is-ancestor", head_sha, "HEAD"]
        )
        behind = (
            None
            if ref is None or not at_the_forge_head or git.current_branch(repo=repo) != branch
            else _commits_behind(repo, target)
        )
        if ref is None or behind is None:
            return BranchUpdate()
        if behind == 0:
            return BranchUpdate(head=git.head_sha(repo=repo))
        if cls.claim(slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha, pr_url=pr_url) is None:
            return BranchUpdate()
        return merge_fetched_target(repo, target)
