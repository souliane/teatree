"""The clones a clone root holds: matched by repo name, or by a commit their history carries."""

import logging
from collections.abc import Callable
from pathlib import Path

from teatree.core.modelkit.git_observations import has_commit_at
from teatree.core.worktree.checkout_scope import path_under_root

logger = logging.getLogger(__name__)


def clone_candidates(workspace: Path, repo_name: str, *, accepts: Callable[[Path], bool] | None = None) -> list[Path]:
    """The literal or flat clone alone when it exists, else every one-level-deep basename match."""

    def matches(path: Path) -> bool:
        return (path / ".git").is_dir() and (accepts is None or accepts(path))

    try:
        literal = path_under_root(workspace, repo_name)
        if literal is None:
            return []
        if matches(literal):
            return [literal]
        if not workspace.is_dir():
            return []
        basename = Path(repo_name).name
        flat = path_under_root(workspace, basename)
        if flat is not None and flat != literal and matches(flat):
            return [flat]
        nested = (
            path_under_root(workspace, f"{entry.name}/{basename}")
            for entry in sorted(workspace.iterdir())
            if entry.is_dir() and entry != literal
        )
        return [path for path in nested if path is not None and path != literal and matches(path)]
    except OSError as exc:
        logger.warning("Cannot scan clones under %s: %s", workspace, exc)
        return []


def find_clone_path(workspace: Path, repo_name: str, *, accepts: Callable[[Path], bool] | None = None) -> Path | None:
    """Resolve ``repo_name`` to an actual git clone under ``workspace``.

    Tries the literal path first (``workspace / repo_name``) so explicit
    ``teatree``-style entries keep working, then the FLAT root
    (``workspace / basename``), then scans one level deep —
    ``workspace / */basename`` — so a bare ``teatree`` from ``--repos teatree``
    finds the namespaced clone at ``workspace/teatree``. Returns ``None``
    when no match exists. Logs a warning when more than one match is found and
    picks the first (alphabetic) so the operator can spot basename collisions in
    the logs.

    The flat rung is what makes a FULL namespace path resolvable. A GitLab repo is
    recorded as ``<group>/<subgroup>/<repo>`` while a clone root commonly holds it
    flat, so the literal probe missed and the one-level scan looked everywhere
    except the root itself — measured as "No git clone found or creatable for
    <group>/<subgroup>/<repo> under <clone-root>".
    It sits ABOVE the one-level scan because a same-basename clone under an
    unrelated namespace may be a different repo entirely, so the root the
    clone root's own layout uses is the better answer.

    A non-existent ``workspace`` resolves to ``None`` (no clone), never a crash:
    the per-overlay worktree root (``~/workspace/t3-workspaces/<overlay>/``)
    need not exist yet on a fresh setup, and ``iterdir()`` would raise
    ``FileNotFoundError`` on the one-level scan otherwise.
    """
    matches = clone_candidates(workspace, repo_name, accepts=accepts)
    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            "Multiple clones match %r under %s; picking %s. Pass --repos with the namespace prefix to disambiguate.",
            repo_name,
            workspace,
            matches[0],
        )
    return matches[0]


def unambiguous_clone_path(workspace: Path, repo_name: str) -> Path | None:
    """The one clone matching *repo_name*; ``None`` when several match instead of the first.

    For a caller that reads a MISSING ref as permission to destroy: a ref absent from one
    of two same-basename clones may live in the other.
    """
    matches = clone_candidates(workspace, repo_name)
    return matches[0] if len(matches) == 1 else None


def clone_holding_commit(workspace: Path, sha: str) -> Path | None:
    """The one clone directly under *workspace* whose history holds commit *sha*; ``None`` for none or several.

    A baked image tree carries its source commit but no history; this finds the clone that history lives in.
    """
    if not workspace.is_dir():
        return None
    holders = [
        entry for entry in sorted(workspace.iterdir()) if (entry / ".git").is_dir() and has_commit_at(str(entry), sha)
    ]
    return holders[0] if len(holders) == 1 else None
