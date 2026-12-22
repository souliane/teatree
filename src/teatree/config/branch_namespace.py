"""The namespace the factory names its ticket branches in, and the checkout layout that follows from it.

The instance declares it as ``instance.branch_prefix`` in its ``repos`` row; unset, it is the deployment mode's
(:func:`teatree.visibility.mode_branch_prefix`). Read at each call: the privileged git pins the row after it has
imported the push rules, so a value read at import would be the mode's.
"""

import hashlib
import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path

from teatree.config.repos_row import readable_declared_row
from teatree.visibility import mode_branch_prefix


def branch_prefix() -> str:
    """The namespace; a declaration that cannot be read raises, so no branch is cut or renamed into a guessed one."""
    return readable_declared_row().branch_prefix or mode_branch_prefix()


def automatic_branch(branch: str) -> re.Match[str] | None:
    """*branch* as ``<prefix><number>-<rest>`` in the namespace, else ``None``."""
    return re.fullmatch(rf"{re.escape(branch_prefix())}(?P<number>\d+)-(?P<rest>.+)", branch)


def ticket_dir_for(workspace: Path, branch: str) -> Path:
    automatic = automatic_branch(branch)
    return workspace / (f"{automatic['number']}-{automatic['rest']}" if automatic else branch)


def worktree_dir_for(workspace: Path, branch: str, repo: str) -> Path:
    return worktree_slot(ticket_dir_for(workspace, branch), repo)


def worktree_slot(ticket_dir: Path, repo: str, *, occupied: AbstractSet[str] = frozenset()) -> Path:
    leaf = Path(repo).name
    if leaf not in occupied:
        return ticket_dir / leaf
    identity = hashlib.sha256(repo.encode()).hexdigest()[:16]
    return ticket_dir / f"{leaf}~{identity}"


def materialized_checkout(extra: Mapping[str, object], repo: str) -> str:
    if path := extra.get("worktree_path"):
        return str(path)
    # Older rows kept the linked checkout here. An absolute main clone is not a worktree.
    legacy = Path(repo)
    return repo if legacy.is_absolute() and (legacy / ".git").is_file() else ""


def checkout_location(extra: Mapping[str, object], *, workspace: Path, branch: str, repo: str) -> str:
    """A worktree row's materialised checkout, else the slot its provision placed it in, else the shared layout."""
    return materialized_checkout(extra, repo) or str(extra.get("slot") or worktree_dir_for(workspace, branch, repo))
