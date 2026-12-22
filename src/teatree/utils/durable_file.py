"""Write a file so that a crash leaves either the old content or the new one, never a part, and the rename survives."""

import os
import tempfile
from pathlib import Path

TEMPORARY_SUFFIX = ".tmp"


def sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_durably(path: Path, text: str, *, mode: int = 0o600) -> None:
    """Write *text* to a temporary file beside *path*, flush it to disk, rename it over *path*, then sync the folder.

    The temporary name starts with a dot and ends in ``.tmp``, so a reader that lists the folder by suffix skips it.
    """
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=TEMPORARY_SUFFIX)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        Path(temporary).chmod(mode)
        Path(temporary).replace(path)
        temporary = ""
        sync_directory(path.parent)
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
