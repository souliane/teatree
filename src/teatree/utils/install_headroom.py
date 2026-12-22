"""Free space on the filesystem a path is, or is about to be, created on."""

import shutil
from pathlib import Path


def free_bytes(path: Path) -> int | None:
    """Free bytes on the filesystem holding *path*, walking up to the nearest existing parent.

    The walk matters on a fresh box, where the directory does not exist yet: its parent is
    on the same filesystem it is about to be created on. ``None`` when nothing on the way up
    can be stat'ed.
    """
    for candidate in (path, *path.parents):
        try:
            return shutil.disk_usage(candidate).free
        except OSError:
            continue
    return None


__all__ = ["free_bytes"]
