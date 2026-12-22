"""The forge's answer to "did this PR's patch change between two of its heads?" (§17.4).

Feeds :func:`teatree.core.merge.head_carry_over.carry_over_head` the PR history and patch ids, read from a
matching local clone, the forge naming only the merge request's target branch. Every fact decided from them
lives in :mod:`teatree.core.merge.git_lineage`.

A read that failed or a head that moved again returns ``None`` (retried, never read as a verdict); a refusal
names the reason, because a patch id over partial data would carry a verdict onto code nobody graded.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
from django.core.exceptions import ImproperlyConfigured

from teatree.backends.gitlab.overlay_api import gitlab_api_for
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.merge.git_lineage import (
    MERGE_TREE_UNAVAILABLE,
    LineageRefusedError,
    LineageUnreadableError,
    fetch_base_and_heads,
    local_lineage,
)
from teatree.core.merge.head_carry_over import LineageReader, PatchLineage, carry_over_head
from teatree.core.merge.head_overlap import target_branch_of
from teatree.core.models import HeadCarryOver
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim
from teatree.core.worktree.clone_paths import matching_clone
from teatree.forge_credentials import resolve_slug_token
from teatree.loop.scanners.github_replay import github_replay_reads
from teatree.utils.forge import forge_from_remote
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


def _refused(reason: str) -> PatchLineage:
    return PatchLineage("", "", descends=False, added_all_merges=False, refusal=reason)


def _answered(host_kind: str, slug: str, pr_id: int, read: Callable[[], PatchLineage]) -> PatchLineage | None:
    try:
        return read()
    except LineageUnreadableError as unreadable:
        logger.warning("head lineage of %s %s#%d unreadable: %s", host_kind, slug, pr_id, unreadable)
        return None
    except LineageRefusedError as refused:
        return _refused(refused.reason)


def _clone_for(repo: Path | None, slug: str) -> Path | None:
    return repo if repo is not None else matching_clone(slug)


def gitlab_target_branch(slug: str, pr_id: int) -> str:
    resolution = resolve_slug_token(slug, forge="gitlab", credential="gitlab_token")
    try:
        merge_request = gitlab_api_for(resolution).get_json(f"projects/{quote(slug, safe='')}/merge_requests/{pr_id}")
    except (httpx.HTTPError, BackendResolutionError, ValueError) as exc:
        msg = f"{slug}!{pr_id} could not be read: {exc}"
        raise LineageUnreadableError(msg) from exc
    if not isinstance(merge_request, dict) or not (target := target_branch_of(merge_request)):
        msg = f"{slug}!{pr_id} names no target branch"
        raise LineageUnreadableError(msg)
    return target


def github_target_branch(slug: str, pr_id: int) -> str:
    # The bot's or the App's read token, never a person's pick: each pick records a grant.
    try:
        reads = github_replay_reads(slug)
        pull = reads.get_json(f"repos/{slug}/pulls/{pr_id}") if reads is not None else None
    except (CommandFailedError, ImproperlyConfigured, ValueError) as exc:
        msg = f"{slug}#{pr_id} could not be read: {exc}"
        raise LineageUnreadableError(msg) from exc
    if not isinstance(pull, dict) or not (target := target_branch_of(pull)):
        msg = f"{slug}#{pr_id} names no target branch, or no GitHub read token is there"
        raise LineageUnreadableError(msg)
    return target


@dataclass(frozen=True, slots=True)
class LocalLineageReader:
    """Reads a :class:`PatchLineage` from the matching local clone; the forge names only the target branch."""

    target_of: Callable[[str, int], str] = gitlab_target_branch
    repo: Path | None = None

    def __call__(self, *, slug: str, pr_id: int, host_kind: str, old_head: str, new_head: str) -> PatchLineage | None:
        clone = _clone_for(self.repo, slug)
        if clone is None or not clone.is_dir():
            return _refused(MERGE_TREE_UNAVAILABLE)
        return _answered(
            host_kind, slug, pr_id, lambda: self._lineage(clone, self.target_of(slug, pr_id), old_head, new_head)
        )

    @staticmethod
    def _lineage(clone: Path, target: str, old_head: str, new_head: str) -> PatchLineage:
        return local_lineage(clone, fetch_base_and_heads(clone, target, (new_head, old_head)), old_head, new_head)


@dataclass(frozen=True, slots=True)
class ForgeLineageReader:
    """The production reader: each forge through a local clone, the forge naming only the target branch."""

    gitlab: LineageReader = LocalLineageReader()
    github: LineageReader = LocalLineageReader(target_of=github_target_branch)

    def __call__(self, *, slug: str, pr_id: int, host_kind: str, old_head: str, new_head: str) -> PatchLineage | None:
        readers = {"gitlab": self.gitlab, "github": self.github}
        if (reader := readers.get(host_kind)) is None:
            logger.warning("head lineage of %s#%d: no reader for host %r; nothing recorded", slug, pr_id, host_kind)
            return None
        return reader(slug=slug, pr_id=pr_id, host_kind=host_kind, old_head=old_head, new_head=new_head)


def carried_head_row(
    *, slug: str, pr_id: int, head_sha: str, host_kind: str, reader: LineageReader
) -> HeadCarryOver | None:
    """The ledger row deciding *head_sha*, or ``None`` when none is recorded yet.

    A failure of the carry itself never blocks the caller — it proceeds exactly as it did before the carry existed.
    """
    try:
        return carry_over_head(slug=slug, pr_id=pr_id, live_head=head_sha, host_kind=host_kind, read_lineage=reader)
    except Exception:
        logger.exception("head carry-over failed for %s#%d at %s", slug, pr_id, head_sha[:8])
        return None


def head_is_carried(*, slug: str, pr_id: int, head_sha: str, host_kind: str, reader: LineageReader) -> bool:
    """Whether *head_sha* arrived from an earlier head with the patch unchanged, so its records may have followed."""
    row = carried_head_row(slug=slug, pr_id=pr_id, head_sha=head_sha, host_kind=host_kind, reader=reader)
    return row is not None and row.outcome == HeadCarryOver.Outcome.CARRIED


def review_head_is_carried(*, slug: str, pr_id: int, head_sha: str, pr_url: str, variant: str) -> bool:
    """Whether a review verdict followed an unchanged patch to *head_sha*: arming another round on it is churn.

    The review-arming handlers read the live forge under their routed token. A head the patch left unchanged
    that nothing reviewed (a branch update on a PR with no verdict) is still reviewed in the normal round.
    """
    row = carried_head_row(
        slug=slug, pr_id=pr_id, head_sha=head_sha, host_kind=forge_from_remote(pr_url), reader=ForgeLineageReader()
    )
    if row is None or not row.reviewed_by_carry:
        return False
    ancestors: set[str] = set()
    prior = row.from_head
    while prior not in ancestors:
        ancestors.add(prior)
        previous = HeadCarryOver.objects.decided(slug=slug, pr_id=pr_id, head=prior)
        if previous is None or not previous.reviewed_by_carry:
            break
        prior = previous.from_head
    return SelfPrReviewClaim.objects.filter(
        slug__iexact=slug.strip(),
        pr_id=pr_id,
        head_sha__in=ancestors,
        variant=variant,
        state=SelfPrReviewClaim.State.RESOLVED,
    ).exists()
