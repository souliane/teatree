"""How much a directory would return if it were removed.

One answer for every reaper that reports what it reclaimed, so a plan's estimate
and the bytes it later claims to have freed are measured the same way.
"""

import os
import stat
from pathlib import Path

_GIB = 1024 * 1024 * 1024
_STAT_BLOCK_BYTES = 512


def allocated_bytes(info: os.stat_result) -> int:
    return 0 if stat.S_ISLNK(info.st_mode) else info.st_blocks * _STAT_BLOCK_BYTES


def dir_size_bytes(directory: Path) -> int:
    """Best-effort allocation of the tree's files, excluding symbolic links."""
    total = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            try:
                total += allocated_bytes((Path(root) / name).lstat())
            except OSError:
                continue
    return total


def dir_size_gb(directory: Path) -> float:
    """:func:`dir_size_bytes` in the unit the freeing plans report."""
    return dir_size_bytes(directory) / _GIB


__all__ = ["allocated_bytes", "dir_size_bytes", "dir_size_gb"]
