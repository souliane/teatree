"""A pre-PR self-review follows its patch to a head that only merged the target in or only changed a run record.

A run record is a path the overlay names as where a run writes its own results.

No pull request exists yet, so nothing is recorded: the checkout answers on demand, measured against the
target branch as freshly fetched from the remote. A base that cannot be fetched carries nothing.
"""

from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from teatree.core.merge.git_lineage import (
    LineageRefusedError,
    LineageUnreadableError,
    fetch_base_and_heads,
    local_lineage,
    unchanged_since_ancestor,
)
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_worktree_checks import dispatch_worktree, worktree_holding
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.worktree.target_branch import bare_target, resolve_target_branch
from teatree.utils import git
from teatree.utils.run import SUBPROCESS_UNREACHABLE


def self_review_carried(ticket: Ticket, repo: str, reviewed: str, head: str) -> bool:
    """Whether *head* of *ticket*'s checkout of *repo* carries the patch a self-review judged at *reviewed*."""
    checkout = ticket.worktrees.filter(repo_path=repo).order_by("pk").first() if repo else dispatch_worktree(ticket)
    if checkout is None or not checkout.worktree_path or not Path(checkout.worktree_path).is_dir():
        return False
    path = Path(checkout.worktree_path)
    try:
        old_head = git.run(repo=str(path), args=["rev-parse", "--verify", "--quiet", f"{reviewed}^{{commit}}"])
        if not old_head:
            return False
        if _only_record_paths_changed(ticket, path, old_head, head):
            return True
        target = bare_target(resolve_target_branch(ticket, str(path)))
        base = fetch_base_and_heads(path, target, (head, old_head))
        return not local_lineage(path, base, old_head, head).refusal_reason
    except (LineageUnreadableError, LineageRefusedError, *SUBPROCESS_UNREACHABLE):
        return False


def _only_record_paths_changed(ticket: Ticket, path: Path, reviewed: str, head: str) -> bool:
    try:
        record_paths = get_overlay_for_ticket(ticket).self_review_neutral_paths
    except ImproperlyConfigured:
        return False
    excluded = [f":(exclude){record}" for record in record_paths]
    return bool(record_paths) and unchanged_since_ancestor(path, reviewed, head, [".", *excluded])


def self_review_answer_stands(ticket: Ticket, answered_at: str, reviewed: str, files: list[str]) -> bool:
    """Whether *reviewed* descends from *answered_at* in *ticket*'s checkout with none of *files* changed since."""
    checkout = worktree_holding(ticket, reviewed)
    if checkout is None or not all(files):
        return False
    try:
        return unchanged_since_ancestor(Path(checkout.worktree_path), answered_at, reviewed, files)
    except SUBPROCESS_UNREACHABLE:
        return False
