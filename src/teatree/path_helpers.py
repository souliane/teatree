"""Checkout and generation-tree discovery helpers, grouped off ``teatree.paths``.

Extracted so ``teatree.paths`` (the path-resolution leaf module) stays under the
module-health LOC cap — these are consumers of its resolution, not part of it.
"""

import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from teatree import paths
from teatree.generation import current_generation
from teatree.git_sha import is_full_git_sha
from teatree.paths import _TRUE_CANONICAL_DATA_DIR, GENERATION_MARKER, data_dir_root, isolated_slug, teatree_source_root

_DIRECTORY_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class PathHelpers:
    """Module-level helpers grouped so the module keeps a readable public surface."""

    @staticmethod
    @contextmanager
    def directory_lock(artifact: Path, *, blocking: bool) -> Generator[bool]:
        try:
            descriptor = os.open(artifact, _DIRECTORY_OPEN_FLAGS)
        except OSError:
            yield False
            return
        locked = False
        try:
            operation = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
            try:
                fcntl.flock(descriptor, operation)
            except OSError:
                yield False
                return
            locked = True
            yield True
        finally:
            if locked:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    @staticmethod
    def true_canonical_data_dir() -> Path:
        """The machine's ONE data dir — never the auto-isolated per-worktree sibling.

        :func:`~teatree.paths.data_dir_root` answers "where does this process keep its
        data", which a process running inside a checkout resolves to
        ``teatree-worktrees/<hash>/``. For a handoff to a reader that is not this
        process — the host launcher on the host — that is the wrong dir twice
        over: nothing looks there, and the worktree reaper deletes it.
        """
        return _TRUE_CANONICAL_DATA_DIR

    @staticmethod
    def within_baked_generation(path: Path) -> bool:
        """*path* lies in an image generation's sealed tree, whose environment the image already installed."""
        return any(PathHelpers.is_baked_generation_root(parent) for parent in (path, *path.resolve().parents))

    @staticmethod
    def is_baked_generation_root(path: Path) -> bool:
        """*path* is the baked tree of the generation this process runs, which carries no ``.git`` by design."""
        return bool(PathHelpers.baked_generation(path))

    @staticmethod
    def baked_generation(path: Path) -> str:
        """The commit a baked tree of the running generation at *path* is stamped with, else ``""``."""
        try:
            stamped = (path / GENERATION_MARKER).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        running = current_generation()
        return stamped if is_full_git_sha(stamped) and (not running or stamped == running) else ""

    @staticmethod
    def core_repo_root(*, root: Path | None = None) -> Path | None:
        """*root* (default :func:`~teatree.paths.teatree_source_root`) when it is a core checkout, else ``None``.

        A non-editable install resolves the arithmetic onto a site-packages tree
        carrying neither marker, so a caller can tell "the destination is absent from
        the tree" from "there is no tree to read" and degrade loudly instead of
        classifying every core path as absent.
        """
        base = root if root is not None else teatree_source_root()
        markers = (base / "src" / "teatree" / "__init__.py", base / "pyproject.toml")
        return base if all(marker.exists() for marker in markers) else None

    @staticmethod
    def browser_session_dir(checkout: Path) -> Path:
        """Where the ``t3 browser`` session of *checkout* keeps its state; removing it ends the session."""
        return data_dir_root() / "browser-sessions" / isolated_slug(checkout)

    @staticmethod
    def get_data_dir(namespace: str) -> Path:
        data_dir = paths.DATA_DIR / namespace
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir


get_data_dir = PathHelpers.get_data_dir
