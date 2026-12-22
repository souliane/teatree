"""Serialize artifact dependencies with deletion on the artifact inode.

Eviction takes a non-blocking lock before its final scan and keeps it through
deletion. Symlink writers take the same lock before checking the source and keep
it until the link exists. If deletion wins, a waiting writer observes the missing
source and creates no dangling link; if the writer wins, the final scan sees its
link and protects the target.
"""

from fnmatch import fnmatchcase
from pathlib import Path

from teatree.path_helpers import PathHelpers

#: The provisioned dependencies eviction may remove. ``.venv-hook*`` is a GLOB because the
#: hook environment's name is platform-scoped (``scripts/hooks/lib/resolve-uv.sh``), so a
#: bind-mounted clone accumulates one per platform that ever ran a hook in it — plus
#: whatever husks a rebuild left beside them. ``mutants`` is mutmut's output tree and ``dist``
#: a build's; they and the last four, tool caches, go only where git ignores the whole directory.
ARTIFACT_NAMES = (
    ".venv",
    ".venv-hook*",
    "node_modules",
    ".nx",
    ".angular",
    "mutants",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
)


artifact_source_lock = PathHelpers.directory_lock


def artifact_name_pattern(name: str) -> str | None:
    """The :data:`ARTIFACT_NAMES` entry *name* matches — a literal or a glob — else ``None``.

    The one place a directory name is resolved to its entry, so discovery, the symlink
    writer and the per-name rebuild inputs cannot disagree about what is an artifact.
    """
    return next((pattern for pattern in ARTIFACT_NAMES if fnmatchcase(name, pattern)), None)


def is_artifact_source(path: Path) -> bool:
    """Whether a provisioned dependency can be removed by artifact eviction."""
    return artifact_name_pattern(path.name) is not None


def artifact_lock_refusal_reason(artifact: Path) -> str:
    """Explain why eviction could not lock *artifact* without weakening safety."""
    if artifact.is_symlink():
        return "it became a symlink"
    return "it is busy or could not be locked for deletion"


__all__ = [
    "ARTIFACT_NAMES",
    "artifact_lock_refusal_reason",
    "artifact_name_pattern",
    "artifact_source_lock",
    "is_artifact_source",
]
