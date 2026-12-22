"""Which runs served inside one process stand in which checkout, readable by every process that asks who works there.

Such a run has no process of its own, so the process table cannot show it to the process serving it, nor to one that
leaves that process out as its ancestor. :func:`standing_in` gives each a record that stays locked exactly as long as
the run lives: the kernel drops the lock of a holder that dies.
"""

import fcntl
import os
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from teatree.paths import data_dir_root
from teatree.utils.env import getenv, scoped_environ

#: Names the run's record in its environment, so a process the run starts knows which run it belongs to.
LIVE_RUN_ENV = "FACTORY_LIVE_RUN"
_SUFFIX = ".run"
#: A record holds one path, and no path is longer.
_RECORD_BYTES = 4096
_END_POLL_SECONDS = 0.05


@dataclass(frozen=True, slots=True)
class _ServedRun:
    task_id: int
    checkout: Path


#: The runs this process serves, by record name. It never opens their records again: on a network filesystem a lock
#: belongs to the process, and closing any descriptor of the file drops it.
_served_here: dict[str, _ServedRun] = {}


def _records_directory() -> Path:
    return data_dir_root() / "live-runs"


def _records_of_other_processes() -> list[Path]:
    try:
        entries = list(_records_directory().iterdir())
    except FileNotFoundError:
        return []
    return [
        entry
        for entry in entries
        if entry.suffix == _SUFFIX and not entry.name.startswith(".") and entry.name not in _served_here
    ]


def _checkout_if_held(record: Path) -> Path | None:
    """The checkout *record* names while its holder lives, else ``None``."""
    try:
        descriptor = os.open(record, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        try:
            # Shared, so two readers never take each other for the holder.
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return Path(os.fsdecode(os.pread(descriptor, _RECORD_BYTES, 0)))
        return None
    finally:
        os.close(descriptor)


def checkouts_of_runs(*, ancestors_left_out: bool) -> tuple[Path, ...]:
    """The checkouts a reader of the process table counts as worked in by a live run.

    A run is no witness against itself in the process serving it, nor, for a reader that leaves its ancestors out, in
    a process it started. Every other reader counts it. Raises ``OSError`` when the records cannot be read.
    """
    askers = getenv(LIVE_RUN_ENV)
    served = tuple(run.checkout for name, run in _served_here.copy().items() if name != askers)
    elsewhere = tuple(
        checkout
        for record in _records_of_other_processes()
        if not (ancestors_left_out and record.name == askers) and (checkout := _checkout_if_held(record)) is not None
    )
    return served + elsewhere


def wait_for_served_sessions_to_end(task_id: int, *, timeout_seconds: float) -> None:
    """Return once this process serves no session of *task_id* but the asker's, or after *timeout_seconds*.

    Only what this process serves is waited for: a command a live run starts must not wait for that very run.
    """
    askers = getenv(LIVE_RUN_ENV)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline and any(
        run.task_id == task_id and name != askers for name, run in _served_here.copy().items()
    ):
        time.sleep(_END_POLL_SECONDS)


@contextmanager
def standing_in(checkout: Path, *, task_id: int) -> Generator[None]:
    """For the block, a run of *task_id* that this process serves stands in *checkout*."""
    # A reader of the process table that does not share the records still finds this descriptor.
    directory = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for dead in (record for record in _records_of_other_processes() if _checkout_if_held(record) is None):
            dead.unlink(missing_ok=True)
        record = _records_directory() / f"{task_id}-{uuid.uuid4().hex}{_SUFFIX}"
        record.parent.mkdir(parents=True, exist_ok=True)
        draft = record.with_name(f".{record.name}")
        lock = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            os.write(lock, os.fsencode(checkout))
            _served_here[record.name] = _ServedRun(task_id, checkout)
            # Named only once locked and written, so no reader takes a live run for a dead one.
            draft.rename(record)
            with scoped_environ({LIVE_RUN_ENV: record.name}):
                yield
        finally:
            draft.unlink(missing_ok=True)
            record.unlink(missing_ok=True)
            _served_here.pop(record.name, None)
            os.close(lock)
    finally:
        os.close(directory)


__all__ = ["LIVE_RUN_ENV", "checkouts_of_runs", "standing_in", "wait_for_served_sessions_to_end"]
