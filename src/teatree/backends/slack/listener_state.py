import fcntl
import os
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from teatree.utils.singleton import singleton

LISTENER_SINGLETON = "slack-listener"
#: How long a successor waits for its predecessor's receiver lock: past a pod's default 30 s stop grace.
LISTENER_STANDBY_SECONDS = 45.0


def listener_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "teatree"


def listener_lock_path() -> Path:
    return listener_data_dir() / f"{LISTENER_SINGLETON}.pid"


@contextmanager
def listener_handoff(*, probe: bool = False) -> Generator[None]:
    # A successor holds this lock before taking the receiver lock, through publication of its identity.
    path = listener_lock_path().with_suffix(".handoff")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as guard:
        fcntl.flock(guard, (fcntl.LOCK_SH | fcntl.LOCK_NB) if probe else fcntl.LOCK_EX)
        yield


@contextmanager
def listener_singleton() -> Generator[Path]:
    with ExitStack() as lease:
        with listener_handoff():
            path = lease.enter_context(
                singleton(LISTENER_SINGLETON, pid_path=listener_lock_path(), wait_seconds=LISTENER_STANDBY_SECONDS)
            )
        yield path
