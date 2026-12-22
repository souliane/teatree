"""A testing, e2e or reviewing run opens on the head of the ticket's open merge request, not on a stale checkout head.

The evidence a run records, the head the ticket records as tested and the head a recorded e2e bypass is matched
against all come from the checkout, and a review reads the checkout's tree. Before such a task opens, a clean checkout
is moved to the merge request head. The own-PR review guard does this for a ticket whose issue is itself a pull
request; this one covers a ticket whose issue is a work item.
A testing or e2e run on a clean checkout holding the merge request head plus commits no remote has runs as it is:
nothing is moved and the ship step pushes the fast-forward. A review cannot record a verdict on those commits, so it is
refused like the other cases. Nothing is discarded: uncommitted changes an ended run left, all of them kept on a
rescue ref of the ticket, are set aside before the move; any other uncommitted change, or commits no remote has
beside a head the checkout lacks, leave it as it is and the task fails with the reason. Any case where the head or
the checkout cannot be read leaves the dispatch as it was.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.own_pr_review_head import carry_attestation
from teatree.agents.unpublished_work import unpublished_work
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import CHECKOUT_AHEAD_OF_ITS_REQUEST
from teatree.core.models import PullRequest, Task, Ticket, Worktree
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.review_checkout import queued_repo, review_checkout, review_pull_requests
from teatree.core.models.review_target import own_pr_review_ref
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.ticket_worktree_checks import mr_worktree
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.review.live_head import live_head_at
from teatree.core.worktree.checkout_state import CheckoutState, checkout_state
from teatree.utils import git
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_remote import slug_from_remote
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError, TimeoutExpired
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

_PHASES = frozenset({"testing", "e2e", "reviewing"})
_FETCH_TIMEOUT_SECONDS = 120.0
_GIT_FAILURES = (OSError, RuntimeError, ValueError, TimeoutExpired, CommandFailedError)
UNPUBLISHED_REASON = CHECKOUT_AHEAD_OF_ITS_REQUEST


@dataclass(frozen=True, slots=True)
class _OpenMr:
    ref: PrRef
    url: str
    worktree: Worktree

    @property
    def path(self) -> str:
        return self.worktree.checkout_path


def open_mr_checkout_refusal(task: Task, *, phase: str) -> str | None:
    """Why *task* must not open on its checkout, else ``None`` at the open MR head (testing, e2e: or ahead of it)."""
    phase = normalize_phase(phase)
    if task.ticket.role != Ticket.Role.AUTHOR:
        return None
    if (target := E2eTaskTarget.read(phase, task.execution_reason)) is not None and target.request_id:
        return _bound_e2e_refusal(task, target)
    if phase not in _PHASES or own_pr_review_ref(task, phase) is not None:
        return None
    if (mr := _open_mr(task)) is None:
        return None
    try:
        return _align(task, mr, phase)
    except _GIT_FAILURES:
        logger.warning("open MR checkout: cannot align %s for task %s", mr.path, task.pk, exc_info=True)
        return None


def _bound_e2e_refusal(task: Task, target: E2eTaskTarget) -> str | None:
    request = PullRequest.objects.open_of(task.ticket).filter(pk=target.request_id).first()
    url = request.url if request is not None else ""
    ref = pr_ref_from_url(url)
    path = task_checkout_path(task)
    if ref is None or not path:
        return "the E2E task's merge request or checkout is unavailable"
    live = live_head_at(slug=ref.slug, pr_id=ref.pr_id, host_kind=ref.host_kind, url=url)
    try:
        if not live.unreadable and live.sha == target.head and git.head_sha(repo=path) == target.head:
            return None
    except _GIT_FAILURES:
        logger.warning("open MR checkout: cannot read the E2E task's checkout", exc_info=True)
    return f"the E2E task's checkout and open merge request no longer both prove head {target.head[:12]}"


def _open_mr(task: Task) -> _OpenMr | None:
    ticket = task.ticket
    rows = review_pull_requests(ticket, task)
    if len(rows) != 1 or (ref := pr_ref_from_url(rows[0].url)) is None:
        return None
    worktree = review_checkout(ticket, task) if queued_repo(task) else mr_worktree(ticket)
    if worktree is None or not worktree.claims_a_path or not Path(worktree.checkout_path).is_dir():
        return None
    return _OpenMr(ref, rows[0].url, worktree)


def _align(task: Task, mr: _OpenMr, phase: str) -> str | None:
    local = git.head_sha(repo=mr.path)
    head = _forge_head(mr)
    if not head or head == local:
        return None
    before = checkout_state(Path(mr.path), ticket=task.ticket)
    if not _is_ticket_checkout(mr, before.branch):
        return None
    stays = f"the checkout {mr.path} stays at {local[:12]} while the open merge request {mr.url} is at {head[:12]}"
    if before.dirty:
        movable = _fetch_head(mr, head) and _keeps_every_commit(mr, local, head)
        if not (movable and _set_aside_leftovers(mr.path, task.ticket.pk)):
            return f"{stays}: it holds uncommitted changes"
        before = checkout_state(Path(mr.path), ticket=task.ticket)
    if not _fetch_head(mr, head):
        return None
    if not _keeps_every_commit(mr, local, head):
        # Commits on top of the head are nothing to move or lose, but a review cannot record a verdict on them.
        refusal = f"{stays}: {UNPUBLISHED_REASON}"
        return None if phase != "reviewing" and _is_ancestor(mr.path, head, local) else refusal
    return _move(task, mr, head, before)


def _set_aside_leftovers(path: str, ticket_pk: int) -> bool:
    hooks = (overlay.set_aside_leftovers for overlay in get_all_overlays().values())
    hook = next(filter(None, hooks), None)
    return hook is not None and bool(hook(path, ticket_pk))


def _forge_head(mr: _OpenMr) -> str:
    head = live_head_at(slug=mr.ref.slug, pr_id=mr.ref.pr_id, host_kind=mr.ref.host_kind, url=mr.url)
    if head.unreadable or not head.sha:
        logger.warning("open MR checkout: the forge did not name the head of %s", mr.url)
        return ""
    return head.sha


def _is_ticket_checkout(mr: _OpenMr, branch: str) -> bool:
    origin = slug_from_remote(git.config_value(repo=mr.path, key="remote.origin.url"))
    return branch == mr.worktree.branch and origin.casefold() == mr.ref.slug.casefold()


def _fetch_head(mr: _OpenMr, head: str) -> bool:
    head_ref = mr.ref.head_ref
    fetch = ForgeGit(mr.path).fetch_here(
        head_ref, head_ref, env=git_env_non_interactive(), timeout=_FETCH_TIMEOUT_SECONDS
    )
    if fetch.returncode != 0:
        logger.warning("open MR checkout: fetching the head of %s exited %d", mr.url, fetch.returncode)
        return False
    return git.run_strict(repo=mr.path, args=["rev-parse", "--verify", f"{head_ref}^{{commit}}"]) == head


def _is_ancestor(path: str, ancestor: str, descendant: str) -> bool:
    return run_with_status(repo=path, args=["merge-base", "--is-ancestor", ancestor, descendant]).returncode == 0


def _keeps_every_commit(mr: _OpenMr, local: str, head: str) -> bool:
    """Whether moving the checkout off *local* keeps every commit: *local* is behind *head*, or it is published."""
    return _is_ancestor(mr.path, local, head) or not unpublished_work(mr.path, mr.worktree.branch)


def parks_for_push(refusal: str) -> bool:
    return refusal.endswith(UNPUBLISHED_REASON)


def _move(task: Task, mr: _OpenMr, head: str, before: CheckoutState) -> str | None:
    git.run_strict(repo=mr.path, args=["reset", "--keep", head])
    after = checkout_state(Path(mr.path), ticket=task.ticket)
    if after.dirty or git.head_sha(repo=mr.path) != head:
        return f"the checkout {mr.path} did not land on the head {head[:12]} of the open merge request {mr.url}"
    carry_attestation(task, mr.worktree, before.digest, after.digest)
    return None
