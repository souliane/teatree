"""A turn's wall clock: seconds since its first tool call, kept in a monotonic marker file."""

import contextlib
import time
from pathlib import Path


def turn_elapsed_seconds(start_file: Path) -> int:
    """Wall-clock seconds since the turn's first tool call; ``0`` when the start cannot be read or written."""
    now = time.monotonic()
    if start_file.is_file():
        try:
            return max(0, int(now - float(start_file.read_text(encoding="utf-8").strip())))
        except (OSError, ValueError):
            return 0
    with contextlib.suppress(OSError):
        start_file.write_text(repr(now), encoding="utf-8")
    return 0
