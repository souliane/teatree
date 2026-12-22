"""The shared ``src/`` bootstrap the cold hooks use to reach ``teatree.*``.

Kept in a module of its own, with no other import, so a gate can reach the
``teatree.hooks`` leaves without pulling in an unrelated gate's helpers (the
verbatim operator-paste gate must stand apart from the term-list and visibility
gates). ``managed_repo`` re-exports it for its existing importers.
"""

import contextlib
import sys
from collections.abc import Generator
from pathlib import Path


@contextlib.contextmanager
def teatree_src_on_path() -> Generator[None]:
    """Put the sibling ``src/`` on ``sys.path`` for the block, then restore it.

    The hook runs in the user's session shell with no guarantee ``teatree`` is
    importable; this is the shared bootstrap the lazy ``teatree.hooks``
    imports in the cold gates rely on.
    """
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    added = src_dir not in sys.path
    if added:
        sys.path.insert(0, src_dir)
    try:
        yield
    finally:
        if added:
            with contextlib.suppress(ValueError):
                sys.path.remove(src_dir)
