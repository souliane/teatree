"""Durable spool for webhook deliveries the control DB could not take at that moment.

The receiver verified the delivery, but the database was locked past ``lock_timeout`` or unreachable (a restart
of the server), which would lose the delivery behind a 503. The verified record is written here as
one JSON file instead, on the same volume the receiver and the worker already share, and the worker drains it
through the ingestion chokepoint, so the delivery is recorded once whatever happens to the database.

A retry preserves the first readable delivery or quarantines a damaged copy before acknowledging the replacement.
The receiver and drainers lock the directory only during file changes. A drainer retains an open descriptor through
database ingestion so a concurrent retry cannot lose its replacement to the old drainer.
"""

import json
import logging
import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from django.conf import settings

from teatree.path_helpers import PathHelpers
from teatree.utils.durable_file import sync_directory, write_durably

logger = logging.getLogger(__name__)

BACKLOG_WARNING = 500
_SUFFIX = ".json"
_QUARANTINE = "quarantine"


def spool_dir() -> Path:
    return Path(settings.WEBHOOK_SPOOL_DIR)


def _file_name(idempotency_key: str) -> str:
    return sha256(idempotency_key.encode()).hexdigest() + _SUFFIX


@contextmanager
def _locked(directory: Path) -> Generator[None]:
    with PathHelpers.directory_lock(directory, blocking=True) as acquired:
        if not acquired:
            msg = f"could not lock webhook spool {directory}"
            raise OSError(msg)
        yield


def load(handle: TextIO) -> dict:
    loaded = json.load(handle)
    if not isinstance(loaded, dict):
        msg = f"{handle.name} does not hold a JSON object"
        raise TypeError(msg)
    key = loaded.get("idempotency_key")
    if isinstance(key, str) and _file_name(key) != Path(handle.name).name:
        msg = "spooled delivery key does not match the queue file"
        raise ValueError(msg)
    return loaded


def _already_queued(target: Path, read_existing: Callable[[TextIO], object]) -> bool:
    try:
        with target.open(encoding="utf-8") as handle:
            read_existing(handle)
            sync_directory(target.parent)
            return True
    except FileNotFoundError:
        return False
    except (ValueError, TypeError):
        pass
    _quarantine(target)
    return False


def spool(idempotency_key: str, record: dict, *, read_existing: Callable[[TextIO], object] = load) -> bool:
    """Keep the first usable record for a key. An acknowledged retry replaces damaged data durably."""
    directory = spool_dir()
    target = directory / _file_name(idempotency_key)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _locked(directory):
            if not _already_queued(target, read_existing):
                write_durably(target, json.dumps(record))
    except (OSError, TypeError, ValueError):
        logger.exception("webhook spool write failed for %s", idempotency_key)
        return False
    return True


def _modified(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None


def pending(limit: int) -> list[Path]:
    """The oldest queued files first, at most *limit*; temporary, quarantined and just-taken files never appear."""
    directory = spool_dir()
    if not directory.is_dir():
        return []
    files = [path for path in directory.glob(f"*{_SUFFIX}") if path.is_file()]
    if len(files) > BACKLOG_WARNING:
        logger.warning(
            "webhook spool backlog: %d files waiting, the database may be locked or the drain stopped", len(files)
        )
    dated = [(modified, path) for path in files if (modified := _modified(path)) is not None]
    dated.sort()
    return [path for _, path in dated[:limit]]


@contextmanager
def open_queued(path: Path) -> Generator[TextIO | None]:
    try:
        handle = path.open(encoding="utf-8")
    except FileNotFoundError:
        yield None
        return
    except OSError:
        logger.exception("webhook spool file %s could not be opened, left for the next tick", path.name)
        yield None
        return
    with handle:
        yield handle


def _quarantine(path: Path) -> None:
    directory = path.parent / _QUARANTINE
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / path.name
    if target.exists():
        target = directory / f"{path.stem}-{uuid4().hex}{path.suffix}"
    path.replace(target)
    sync_directory(directory)


def finish(handle: TextIO, *, quarantine: bool = False) -> bool:
    """Retire only the file this drainer read, even if a retry published a replacement during ingestion."""
    path = Path(handle.name)
    try:
        with _locked(path.parent):
            if not os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                return False
            if quarantine:
                _quarantine(path)
            else:
                path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.exception("webhook spool file %s could not be retired, left for the next tick", path.name)
        return False
    return True
