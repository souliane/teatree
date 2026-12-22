"""The memory a run's container used, read from its own cgroup and left beside the runner's socket for the worker."""

import json
import logging
import threading
from pathlib import Path
from typing import Self

from teatree.utils.ram_scope import MEMORY_EVENTS, read_cgroup_memory_events

CGROUP_DIR = Path("/sys/fs/cgroup")
RECORD_NAME = "memory.json"
SAMPLE_SECONDS = 5.0

logger = logging.getLogger(__name__)


def read() -> dict[str, int | None]:
    try:
        peak = int((CGROUP_DIR / "memory.peak").read_text())
    except (OSError, ValueError):
        return {}
    try:
        kills = read_cgroup_memory_events(CGROUP_DIR / MEMORY_EVENTS).get("oom_kill")
    except (OSError, ValueError):
        kills = None
    return {"peak_bytes": peak, "oom_kills": kills}


def note(slot_dir: Path) -> str:
    try:
        seen = json.loads((slot_dir / RECORD_NAME).read_text())
    except (ValueError, OSError):
        return ""
    if not isinstance(seen, dict) or type(peak := seen.get("peak_bytes")) is not int or peak < 0:
        return ""
    kills = seen.get("oom_kills")
    killed = kills if type(kills) is int and kills >= 0 else "unknown"
    final = "" if seen.get("final") is True else " (final peak unconfirmed)"
    return f"; last memory recorded: peak {peak} bytes, oom_kill {killed}{final}"


class MemoryRecorder:
    """Writes the container's memory figures into *record* every few seconds and once more when the run ends."""

    def __init__(self, record: Path) -> None:
        self._record = record
        self._ended = threading.Event()
        self._thread = threading.Thread(target=self._sample_until_ended, name="factory-agent-memory", daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._ended.set()
        self._thread.join()
        if seen := self._write(final=True):
            logger.info("the run ended with %s", seen)

    def _sample_until_ended(self) -> None:
        while not self._ended.wait(SAMPLE_SECONDS):
            self._write(final=False)

    def _write(self, *, final: bool) -> dict[str, int | None]:
        if not (seen := read()):
            return {}
        staged = self._record.with_suffix(".tmp")
        try:
            staged.write_text(json.dumps({**seen, "final": final}))
            staged.replace(self._record)
        except OSError:
            return {}
        return seen
