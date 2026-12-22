"""Where a ``Worktree`` row's checkout lives on disk."""

from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config.branch_namespace import checkout_location

if TYPE_CHECKING:
    from teatree.core.models import Worktree


def resolve_worktree_path(workspace: Path, worktree: "Worktree") -> str:
    """Return the on-disk worktree path, preferring extras and falling back to the canonical layout.

    Provisioning records ``worktree_path`` in ``Worktree.extra`` after a
    successful ``git worktree add``. When that record is missing (extras lost,
    row created before the path was set, manual provisioning), fall back to the slot the provision recorded
    when it created the row, else the shared ``<workspace>/<branch>/<repo-leaf>`` layout
    (:func:`~teatree.config.branch_namespace.checkout_location`).
    """
    return checkout_location(worktree.extra or {}, workspace=workspace, branch=worktree.branch, repo=worktree.repo_path)
