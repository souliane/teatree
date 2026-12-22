"""The report, published where the Django-free hooks read it (the `standing_directives_cache` pattern)."""

import datetime as dt
import json
import os
import tempfile
import time
from pathlib import Path

from teatree.owner_asks.owner_ask_pointer import SNAPSHOT_FILENAME, SNAPSHOT_SCHEMA
from teatree.owner_asks.report import StatusDocument, build
from teatree.paths import primary_data_dir

FILE_MODE = 0o600
REPUBLISH_AFTER_SECONDS = 60


def path() -> Path:
    return primary_data_dir(os.environ) / SNAPSHOT_FILENAME


class PublishedSnapshot(StatusDocument):
    schema: int
    written_at: float


def publish(document: StatusDocument) -> PublishedSnapshot:
    published = PublishedSnapshot(schema=SNAPSHOT_SCHEMA, written_at=time.time(), **document)
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, staged = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(published, stream)
        Path(staged).chmod(FILE_MODE)
        Path(staged).replace(target)
    finally:
        Path(staged).unlink(missing_ok=True)
    return published


def publish_current(now: dt.datetime) -> PublishedSnapshot:
    return publish(build(now).document)


def republish_when_old() -> bool:
    """Publish again when the file is missing, unreadable or at least a minute old; whether it did."""
    try:
        written_at = float(json.loads(path().read_text(encoding="utf-8"))["written_at"])
    except (OSError, ValueError, KeyError, TypeError):
        written_at = 0.0
    if time.time() - written_at < REPUBLISH_AFTER_SECONDS:
        return False
    publish_current(dt.datetime.now(dt.UTC))
    return True
