"""Symlink-tolerant worktree matching; canonical layouts live in PathHelpers.

The canonical layout is ``<workspace>/<branch>/<repo-leaf>``. The matching lives here
and PathHelpers owns the layout, so model-level claims and teardown share the same
coordinates without a dependency from models back into core.

Django-free, with mount spellings from ``teatree.mount_identity``. Callers pass
``workspace``, ``branch`` and ``repo`` explicitly, so the helpers stay free of config + model imports and sit at the
bottom of the dependency graph. The branch source legitimately differs per
caller (``ticket.extra['branch']`` for the provision/intake path that names the
shared ticket dir; the per-repo ``Worktree.branch`` for the cleanup fallback,
whose ticket may carry no ``extra['branch']`` at all), so the layout JOIN — not
the branch — is what these helpers centralise.
"""

from collections.abc import Iterable
from pathlib import Path

from teatree.mount_identity import MountTable, parsed_mount_table, read_mount_table


def _local_paths(path: str) -> tuple[list[str], str]:
    """Literal and resolved spellings, plus the resolved path, without mount expansion."""
    candidates: list[str] = [path]
    resolved = str(Path(path).resolve())
    if resolved != path:
        candidates.append(resolved)
    return list(dict.fromkeys(candidates)), resolved


def _candidate_paths(path: str, *, mount_table: MountTable | None = None) -> list[str]:
    """Return literal, resolved and verified mount spellings for DB lookups."""
    candidates, resolved = _local_paths(path)
    table = mount_table if mount_table is not None else parsed_mount_table(read_mount_table())
    candidates.extend(table.spellings(path, resolved=resolved))
    return list(dict.fromkeys(candidates))


def path_spellings(paths: Iterable[str | Path]) -> set[str]:
    """Expand each path into its literal, resolved and verified mount spellings."""
    table = parsed_mount_table(read_mount_table())
    return {spelling for path in paths for spelling in _candidate_paths(str(path), mount_table=table)}


def path_is_within(
    path: str | Path,
    root: str | Path,
    *,
    mount_table: MountTable | None = None,
) -> bool:
    """Whether a literal, resolved or verified mount spelling lies under *root*."""
    if Path(path).is_relative_to(root):
        return True
    table = mount_table if mount_table is not None else parsed_mount_table(read_mount_table())
    resolved = str(Path(path).resolve())
    local_roots, _ = _local_paths(str(root))
    return any(
        Path(alias).is_relative_to(ancestor)
        for alias in table.spellings(str(path), resolved=resolved)
        if alias not in {str(path), resolved}
        for ancestor in local_roots
    )


def paths_match(a: str | Path, b: str | Path) -> bool:
    """Whether *a* and *b* match through symlinks or verified mount aliases.

    The pairwise form of the matcher the DB-lookup sites in :mod:`teatree.core.intake.resolve`
    already use via ``filter(extra__worktree_path__in=_candidate_paths(...))``. Two
    paths match when their candidate spellings coincide, so a resolved symlink matches
    its source. The ``reconcile`` stale-dir scan and ``worktree_collision``
    own-dir exclusion use this matcher to share the DB lookup's symlink and
    mount tolerance. :func:`path_is_within` handles descendants.
    """
    table = parsed_mount_table(read_mount_table())
    return not set(_candidate_paths(str(a), mount_table=table)).isdisjoint(_candidate_paths(str(b), mount_table=table))
