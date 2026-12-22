"""A unix socket that appears at its path only once it listens with its final mode."""

import socket
from collections.abc import Callable
from pathlib import Path

STAGING_SUFFIX = ".tmp"


def staging_path(path: Path) -> Path:
    return path.with_suffix(STAGING_SUFFIX)


def bind_staged(
    path: Path, *, backlog: int, mode: int = 0o600, before_reveal: Callable[[Path], None] | None = None
) -> socket.socket:
    staging = staging_path(path)
    for stale in (staging, path):
        stale.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(staging))
        staging.chmod(mode)
        listener.listen(backlog)
        if before_reveal is not None:
            before_reveal(staging)
        staging.replace(path)
    except BaseException:
        listener.close()
        staging.unlink(missing_ok=True)
        raise
    return listener
