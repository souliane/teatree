"""The directory the owner's coordinator session starts in: its own, never a ticket checkout."""

from pathlib import Path

from teatree import paths


def coordinator_workdir() -> Path:
    path = paths.DATA_DIR / "coordinator"
    path.mkdir(parents=True, exist_ok=True)
    return path
