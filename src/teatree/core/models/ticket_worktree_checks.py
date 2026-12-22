"""Per-worktree git checks for a ticket.

Pure helpers over a ``Worktree``'s on-disk git state, used by ``Ticket`` to
decide whether a worktree has shippable commits or uncommitted tracked changes.
Kept at module scope — no DB access, no ``Ticket`` import — so ``ticket.py``
stays under the module-health LOC cap.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.apps import apps

from teatree.core.modelkit.git_observations import (
    WorktreeProbeUnverifiableError,
    checkout_reads,
    has_commit_at,
    head_at,
    skip_unread_checkout,
)
from teatree.core.modelkit.project_repo_identity import (
    ProjectRepoIdentity,
    checkout_project,
    project_repo_identity_for_ticket,
)
from teatree.core.models.ticket_checkouts import ticket_worktrees
from teatree.utils import git
from teatree.utils.git_default_branch import origin_default_branch_or_local_main
from teatree.utils.git_replay import read_git_batch
from teatree.utils.run import CommandFailedError, TimeoutExpired

if TYPE_CHECKING:
    from teatree.core.models.pull_request import PullRequest
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree

logger = logging.getLogger(__name__)


def dispatch_worktree(ticket: "Ticket") -> "Worktree | None":
    """The row of the checkout a dispatched agent runs in for *ticket*, or ``None``.

    The first worktree, by pk, whose recorded path still exists on disk.
    """
    for worktree in ticket_worktrees(ticket, include_parts=False):
        path = worktree.worktree_path
        if path and Path(path).is_dir():
            return worktree
    return None


def dispatch_worktree_path(ticket: "Ticket") -> str:
    """On-disk worktree path a dispatched agent runs in for *ticket*, or ''.

    Before provisioning, or after the recorded paths disappear, skill selection can
    still resolve the ticket's clone. With no root it keeps phase and configured
    skills and skips checkout detection.
    """
    worktree = dispatch_worktree(ticket)
    return worktree.worktree_path if worktree else ""


def worktree_holding(ticket: "Ticket", sha: str) -> "Worktree | None":
    """The on-disk worktree of *ticket* whose repository has commit *sha*; the only one when none has it."""
    on_disk = [
        worktree
        for worktree in ticket_worktrees(ticket)
        if worktree.worktree_path and Path(worktree.worktree_path).is_dir()
    ]
    if len(on_disk) == 1:
        return on_disk[0]
    return next((worktree for worktree in on_disk if has_commit_at(worktree.worktree_path, sha)), None)


def worktree_head_sha(ticket: "Ticket") -> str:
    """The git HEAD of *ticket*'s dispatch worktree; '' when unknown."""
    path = dispatch_worktree_path(ticket)
    return head_at(path) if path else ""


def _full_repo_path(identity: ProjectRepoIdentity, repo: str) -> str:
    return identity.canonical(repo).strip("/").lower()


def _open_mr_repos(ticket: "Ticket") -> set[str]:
    """The full paths of the repos *ticket* has an open merge request in."""
    pull_request_model = cast("type[PullRequest]", apps.get_model("core", "PullRequest"))
    open_requests = pull_request_model.objects.filter(ticket=ticket).exclude(
        state__in=[pull_request_model.State.CLOSED, pull_request_model.State.MERGED]
    )
    identity = project_repo_identity_for_ticket(ticket)
    return {_full_repo_path(identity, repo) for repo in open_requests.values_list("repo", flat=True)} - {""}


def _worktree_of(ticket: "Ticket", repos: set[str]) -> "Worktree | None":
    """The one on-disk worktree whose repo is one of *repos*; ``None`` when none or several match."""
    identity = project_repo_identity_for_ticket(ticket)
    worktrees = [
        worktree
        for worktree in ticket_worktrees(ticket)
        if checkout_project(_full_repo_path(identity, worktree.repo_path), repos) in repos
        and worktree.worktree_path
        and Path(worktree.worktree_path).is_dir()
    ]
    return worktrees[0] if len(worktrees) == 1 else None


def _checkout_of(ticket: "Ticket", repos: set[str]) -> str:
    """The on-disk checkout of the one worktree whose repo is one of *repos*; '' when none or several match."""
    worktree = _worktree_of(ticket, repos)
    return worktree.worktree_path if worktree else ""


def mr_worktree(ticket: "Ticket") -> "Worktree | None":
    """The worktree of the one repo *ticket*'s open merge requests live in, matched on namespace and name."""
    return _worktree_of(ticket, _open_mr_repos(ticket))


def mr_worktree_path(ticket: "Ticket") -> str:
    """The on-disk checkout of the one repo *ticket*'s open merge requests live in, matched on namespace and name.

    '' when the ticket has no open merge request, they live in several repos, or no single checkout is that repo's.
    """
    worktree = mr_worktree(ticket)
    return worktree.worktree_path if worktree else ""


def delivery_head_sha(ticket: "Ticket") -> str:
    """The HEAD of the checkout *ticket*'s merge request ships from; '' when that checkout cannot be told.

    A ticket with no open merge request yet has its dispatch worktree's HEAD.
    """
    repos = _open_mr_repos(ticket)
    if not repos:
        return worktree_head_sha(ticket)
    path = _checkout_of(ticket, repos)
    return head_at(path) if path else ""


def worktree_has_commits_ahead(worktree: "Worktree") -> bool:
    """Whether a recorded checkout has commits ahead of its base branch.

    A missing path, branch, or directory returns False: no local checkout evidence.
    A failed probe of a present checkout raises so review can hold the ticket
    instead of treating unreadable work as verified absence.
    """
    repo_path = worktree.checkout_path
    branch = worktree.branch
    if not repo_path or not branch:
        return False
    if not Path(repo_path).is_dir():
        return False
    base = origin_default_branch_or_local_main(repo_path)
    try:
        return git.rev_count(repo=repo_path, range_spec=f"{base}..{branch}") > 0
    except (CommandFailedError, ValueError, OSError) as exc:
        # A PRESENT checkout whose commit-count probe could not be verified. Do
        # NOT return False (which routes review() → dispose_unshippable_review()
        # → a shipping hold, on a transient git error).
        # Surface it typed so the caller holds/skips the tick.
        logger.warning(
            "worktree_has_commits_ahead: could not verify commits ahead for %s (%s..%s): %s",
            repo_path,
            base,
            branch,
            exc,
        )
        msg = f"could not verify commits ahead for {repo_path} ({base}..{branch})"
        raise WorktreeProbeUnverifiableError(msg) from exc


def worktree_tracked_dirty_path(worktree: "Worktree") -> str | None:
    """Return the worktree's on-disk path iff it has uncommitted *tracked* changes.

    Reads :func:`git.has_tracked_changes`, the same read the shippable-work
    decision makes, with the tracked-vs-untracked distinction: staged and
    unstaged tracked modifications are what a transition must refuse. Untracked
    scratch never blocks (the loop legitimately leaves it around, and a
    fast-forward never conflicts with it).

    Path resolution mirrors :func:`worktree_has_commits_ahead`. A present
    checkout whose status cannot be read is skipped, and refused inside a strict block.
    """
    repo_path = worktree.checkout_path
    return repo_path if _dirty(repo_path, state=_tracked_state(repo_path)) else None


def _tracked_state(path: str) -> bool | None:
    """Whether the checkout at *path* holds tracked changes; ``None`` when it is present and git cannot read it."""
    if not path or not Path(path).is_dir():
        return False
    try:
        return git.has_tracked_changes(path)
    except (CommandFailedError, OSError, TimeoutExpired):
        return None


def _dirty(path: str, *, state: bool | None) -> bool:
    if state is None:
        skip_unread_checkout(f"could not read tracked status in {path}")
    return bool(state)


def collect_dirty_worktree_paths(ticket: "Ticket", *, strict: bool = False) -> list[str]:
    """Return the on-disk paths of every ``ticket`` worktree with uncommitted tracked changes.

    Backs ``Ticket._refuse_if_worktree_dirty`` (preflight, moved out here
    in the LOC-ratchet split): a worktree with uncommitted *tracked*
    changes must not let its ticket's FSM advance — the agent has to commit
    or discard first. We do NOT auto-stash: teatree worktrees share one
    ``.git`` so a stash is repo-global and would clobber an unrelated
    branch's work (the foreign-stash hazard).

    Untracked-only files do not block (the distinction): a
    fast-forward never conflicts with untracked scratch, and the loop
    legitimately leaves scratch files around — only a tracked modification
    is the refusal trigger. A present checkout git cannot read is skipped, and
    refused when *strict*, for a transition that holds and retries.
    """
    paths = tuple(wt.checkout_path for wt in ticket_worktrees(ticket))
    states = read_git_batch("tracked-dirty-paths", paths, lambda: tuple(_tracked_state(path) for path in paths))
    with checkout_reads(strict=strict):
        return [path for path, state in zip(paths, states, strict=True) if _dirty(path, state=state)]
