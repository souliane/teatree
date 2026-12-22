"""Provision a cold-review worktree at the EXACT pushed head, or hard-fail.

The cold-review bug: a reviewer told to ``git worktree add <dir> origin/<branch>``
hit a collision when that branch was already checked out in another worktree on
the same machine. The ``worktree add`` failed and the agent silently fell back to
a pre-existing checkout one commit behind the pushed head, reviewing a stale tree
and producing a spurious CHANGES_NEEDED.

:func:`add_review_worktree_at_head` is the verify-or-fail seam the review path
uses instead of a raw ``worktree add <branch>``: a detached exact-SHA
checkout that cannot collide with a branch worktree, plus a head-SHA assertion
that raises rather than ever returning a tree it could not prove is the reviewed
head.
"""

import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from teatree.utils.git import head_sha, worktree_remove
from teatree.utils.git_run import git_env_non_interactive
from teatree.utils.git_worktree import LOCKED_FROM_THE_START
from teatree.utils.run import TimeoutExpired, run_checked

_FETCH_TIMEOUT_SECONDS = 120.0
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReviewCheckoutDirectory:
    parent: str
    name: str


class StaleReviewCheckoutError(RuntimeError):
    """The review worktree's HEAD did not match the expected PR head SHA.

    Raised by :func:`add_review_worktree_at_head` instead of silently falling
    back to a possibly-stale tree — a cold review must run against the exact
    pushed head or not at all.
    """


def add_review_worktree_at_head(
    repo: str,
    *,
    ref: str,
    expected_sha: str,
    remote: str = "origin",
    base_dir: str | ReviewCheckoutDirectory | None = None,
) -> str:
    """Materialise a review worktree at the EXACT pushed head, or hard-fail.

    Forecloses both halves of the stale-checkout path:

    1. It fetches ``ref`` from ``remote`` into a private ref and checks out the
    verified expected SHA in a guaranteed-unique temp dir under ``base_dir``
    (default: the system temp dir). A detached SHA
    checkout binds no branch, so it can never collide with an existing branch
    worktree — the failure mode that triggered the stale fallback disappears.
    2. After the add, it asserts ``git rev-parse HEAD`` equals ``expected_sha``
    and raises :class:`StaleReviewCheckoutError` on any divergence, removing the
    bad worktree first. It never returns a tree it could not prove is the
    reviewed head.

    Returns the absolute path of the worktree to review. The caller removes it
    with :func:`teatree.utils.git.worktree_remove` when the review is done.
    """
    if not _REMOTE_NAME.fullmatch(remote):
        message = f"{remote!r} is not the name of a remote; name one the clone has, such as origin"
        raise StaleReviewCheckoutError(message)
    private_ref = f"refs/t3/review/{uuid4().hex}"
    try:
        run_checked(
            ["git", "-C", repo, "fetch", "--no-tags", "--end-of-options", remote, f"+{ref}:{private_ref}"],
            env=git_env_non_interactive(),
            timeout=_FETCH_TIMEOUT_SECONDS,
        )
        fetched_sha = run_checked(
            ["git", "-C", repo, "rev-parse", "--verify", f"{private_ref}^{{commit}}"],
            timeout=_FETCH_TIMEOUT_SECONDS,
        ).stdout.strip()
        if fetched_sha != expected_sha:
            message = (
                f"review checkout HEAD {fetched_sha[:12]} != expected PR head {expected_sha[:12]} "
                f"(ref {ref!r}); refusing to review a divergent tree"
            )
            raise StaleReviewCheckoutError(message)
        if isinstance(base_dir, ReviewCheckoutDirectory):
            directory = Path(base_dir.parent) / base_dir.name
            directory.mkdir(mode=0o700)
            worktree_dir = str(directory)
        else:
            worktree_dir = tempfile.mkdtemp(prefix="t3-review-", dir=base_dir)
        try:
            run_checked(
                ["git", "-C", repo, "worktree", "add", *LOCKED_FROM_THE_START, "--detach", worktree_dir, expected_sha],
                timeout=_FETCH_TIMEOUT_SECONDS,
            )
            actual_sha = head_sha(worktree_dir)
            if actual_sha != expected_sha:
                message = f"review checkout HEAD {actual_sha[:12]} != expected PR head {expected_sha[:12]}"
                raise StaleReviewCheckoutError(message)
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            worktree_remove(repo=repo, path=worktree_dir)
            raise
        return worktree_dir
    finally:
        try:
            run_checked(["git", "-C", repo, "update-ref", "-d", private_ref], timeout=_FETCH_TIMEOUT_SECONDS)
        except (OSError, RuntimeError, TimeoutExpired) as exc:
            logger.warning("Could not remove private review ref %s: %s", private_ref, exc)
