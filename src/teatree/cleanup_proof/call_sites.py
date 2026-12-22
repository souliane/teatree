"""What the cleanup-proof patches call before removing or recording generated files."""

from pathlib import Path

from teatree.cleanup_proof.removal_verdict import Removal, assess_relocation, assess_removal
from teatree.core.models import Worktree
from teatree.core.worktree.clone_paths import resolve_clone_path
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.core.worktree.worktree_location import resolve_worktree_path
from teatree.utils import git


def row_refusal(worktree: Worktree, workspace: Path) -> str:
    """Why the reaper keeps this row's checkout, or ``""`` when the proof clears it."""
    clone = resolve_clone_path(workspace, worktree) or workspace / worktree.repo_path
    checkout = Path(resolve_worktree_path(workspace, worktree))
    verdict = assess_removal(Removal(clone, checkout, _held_branch(checkout, worktree.branch), worktree), fresh=False)
    return "" if verdict.admissible else f"{verdict.sentence()} — keeping {checkout}"


def prune_refusal(clone: str, name: str, wt_path: str, *, dry_run: bool) -> str:
    """Why a prune pass keeps branch ``name`` and its worktree (``wt_path`` may be empty), or ``""``."""
    row = match_worktree_by_path(wt_path) if wt_path else None
    removal = Removal(Path(clone), Path(wt_path) if wt_path else None, name, row)
    return assess_removal(removal, fresh=not dry_run).sentence()


def provisioning_refusal(clone: Path, checkout: Path, branch: str | None) -> str:
    verdict = assess_removal(Removal(clone, checkout, branch))
    return "" if verdict.admissible else verdict.sentence()


def relocation_refusal(checkout: Path, branch: str) -> str:
    verdict = assess_relocation(checkout, branch)
    return "" if verdict.admissible else verdict.sentence()


def _held_branch(checkout: Path, slug: str) -> str | None:
    held = git.current_branch(str(checkout)) if checkout.is_dir() else ""
    if not held:
        return slug
    return None if held == git.DETACHED_HEAD else held
