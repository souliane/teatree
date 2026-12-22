"""What removing a file or tree returns, read from the filesystem's own block counts."""

from pathlib import Path

_STAT_BLOCK_BYTES = 512


def allocated_space(*paths: Path) -> int:
    files = (file for path in paths for file in ([path] if path.is_file() else path.rglob("*")))
    return sum(file.lstat().st_blocks * _STAT_BLOCK_BYTES for file in files if file.is_file() and not file.is_symlink())
