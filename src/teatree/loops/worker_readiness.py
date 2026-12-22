"""Whether the worker is alive, read from its files alone: the worker pod's liveness probe runs this module.

Ready means init finished this boot, this pod's worker holds the lock with a heartbeat of that boot taken after it,
under :data:`MAX_HEARTBEAT_AGE_SECONDS` old, and that beat says the worker admits work or was switched off on purpose.
No Django, no database: a worker hung on either still fails the probe, and the kubelet restarts it.
"""

import fcntl
import os
import sys
import time
from pathlib import Path

from teatree.loops.worker_health import HEARTBEAT_NAME, heartbeat_dir, read_fields, ready_generation
from teatree.utils.singleton import (
    DEPLOYMENT_WORKER_ROLE,
    WORKER_SINGLETON,
    HolderVerdict,
    current_context,
    holder_verdict,
    read_holder,
)

MAX_HEARTBEAT_AGE_SECONDS = 30
MAX_CLOCK_SKEW_SECONDS = 5
MAX_EPOCH_DIGITS = 12
#: The heartbeat's admission words, as the worker writes them (teatree.loops.enable_verdict.FleetAdmission).
ADMITS = "admits"
NONE = "none"


def _worker_lock_held(health_dir: Path) -> bool:
    path = health_dir / f"{WORKER_SINGLETON}.pid"
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = read_holder(path)
            return (
                holder is not None
                and holder.context.role == DEPLOYMENT_WORKER_ROLE
                and holder_verdict(holder, current_context()) == HolderVerdict.SAME_CONTEXT
            )
        else:
            return False
    except OSError:
        return False
    finally:
        os.close(fd)


def _fresh_beat(health_dir: Path, generation: str) -> dict[str, str] | None:
    beat = read_fields(health_dir / HEARTBEAT_NAME)
    if beat is None or beat.get("generation") != generation:
        return None
    epoch = beat.get("epoch", "")
    if not epoch.isascii() or not epoch.isdecimal() or len(epoch) > MAX_EPOCH_DIGITS:
        return None
    age = time.time() - int(epoch)
    return beat if -MAX_CLOCK_SKEW_SECONDS <= age <= MAX_HEARTBEAT_AGE_SECONDS else None


def _admits_or_off_on_purpose(beat: dict[str, str]) -> bool:
    return (beat.get("admission"), beat.get("active")) in {(ADMITS, "1"), (NONE, "0")}


def ready(health_dir: Path | None = None) -> bool:
    folder = heartbeat_dir() if health_dir is None else health_dir
    generation = ready_generation(folder)
    if generation is None:
        return False
    beat = _fresh_beat(folder, generation)
    if beat is None or not _admits_or_off_on_purpose(beat):
        return False
    try:
        # A beat older than the lock is the previous worker's.
        if (folder / HEARTBEAT_NAME).stat().st_mtime_ns < (folder / f"{WORKER_SINGLETON}.pid").stat().st_mtime_ns:
            return False
    except OSError:
        return False
    return _worker_lock_held(folder)


def main() -> int:
    return 0 if ready() else 1


if __name__ == "__main__":
    sys.exit(main())
