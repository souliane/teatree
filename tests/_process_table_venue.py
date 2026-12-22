"""Host and pod fixtures for process table readers."""

import os
import subprocess
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from teatree.core.cleanup import process_table, venue_table_publisher
from teatree.core.cleanup.process_table import ProcessTable
from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE, ROLE_SETTING

#: What the synthetic tables call THIS process. Deliberately not ``os.getpid()``:
#: a bind-mounted host ``/proc`` numbers this process by its HOST pid, so a reader
#: that trusts ``os.getpid()`` names a different process entirely and must go red.
#: Above Linux's pid ceiling (2**22), so it never equals a worker's real pid or a pid a test places.
THIS_PROCESS_PID = str(2**22 + 1)


@contextmanager
def pinned_process_table(*, venue: Path, host: Path) -> Generator[None]:
    """Both roots named, so which table answers is the test's choice and not the box's."""
    with (
        patch.dict(os.environ, {KUBERNETES_HOST_VARIABLE: "", ROLE_SETTING: ""}),
        patch.object(process_table, "_HOST_PROC_ROOT", host),
        patch.object(process_table, "_OWN_PROC_ROOT", venue),
        patch.object(process_table, "_CONTAINER_MARKERS", ()),
    ):
        yield


@contextmanager
def pod_venue(
    *,
    venue: Path,
    marker: Path,
    roster: Callable[[], tuple[str, ...] | None] | None = lambda: (),
    kubernetes: bool = False,
) -> Generator[None]:
    """A container with no host table whose overlay answers *roster*: the shape of a Kubernetes pod."""
    if not kubernetes:
        marker.touch()
    overlay = SimpleNamespace(process_table_peers=roster)
    with (
        patch.dict(os.environ, {KUBERNETES_HOST_VARIABLE: "10.0.0.1" if kubernetes else ""}),
        patch.object(process_table, "_HOST_PROC_ROOT", marker.parent / "no-host-proc"),
        patch.object(process_table, "_OWN_PROC_ROOT", venue),
        patch.object(process_table, "_CONTAINER_MARKERS", (marker,)),
        patch("teatree.core.overlay_loader.get_all_overlays", return_value={"pod-overlay": overlay}),
    ):
        yield


@contextmanager
def answering_peer(pod: str, table: ProcessTable | Callable[[], ProcessTable]) -> Generator[None]:
    """A peer pod's real publisher answering every request with *table*, as its own ``/proc`` would."""
    stop = threading.Event()
    read = table if callable(table) else lambda: table
    thread = threading.Thread(
        target=venue_table_publisher.serve, args=(pod, read), kwargs={"stop": stop, "poll_seconds": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


@contextmanager
def child_working_in(directory: Path) -> Generator[None]:
    """A real process of this pod whose working directory is *directory*, visible in the real ``/proc``."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=directory)
    try:
        yield
    finally:
        child.kill()
        child.wait(timeout=5)


def this_process_in(root: Path) -> Path:
    """Place THIS process in *root* the way a procfs does — a ``self`` link and a pid dir.

    Every synthetic table needs it, because a reaper that cannot tell which pid is
    its own folds its own open descriptors into the answer and reads its own
    deletion lock as somebody else's work.
    """
    own = root / THIS_PROCESS_PID
    (own / "fd").mkdir(parents=True, exist_ok=True)
    self_link = root / "self"
    if not self_link.exists():
        self_link.symlink_to(THIS_PROCESS_PID)
    return own


def holding(pid_dir: Path, path: Path, *, descriptor: str = "3") -> None:
    """Give *pid_dir* an open descriptor on *path* — the shape a directory lock presents."""
    fds = pid_dir / "fd"
    fds.mkdir(parents=True, exist_ok=True)
    (fds / descriptor).symlink_to(path)


@contextmanager
def blinded_process_table(absent: Path) -> Generator[None]:
    """No table this venue can read — the fail-closed case."""
    with pinned_process_table(venue=absent, host=absent):
        yield


def usable_process_table(root: Path, *, working_in: Path) -> Path:
    """A readable host table: one OTHER process placed at *working_in*, plus this one."""
    other = root / "1"
    other.mkdir(parents=True)
    (other / "cwd").symlink_to(working_in)
    (other / "exe").symlink_to(working_in / "bin" / "process")
    this_process_in(root)
    return root


@contextmanager
def nested_venue(root: Path, *, host_nspid: str = "NSpid:\t41\t7\n") -> Generator[None]:
    """This process seen from the host table at *host_nspid*, in venue pid namespace ``pid:[42]``."""
    host = usable_process_table(root / "host", working_in=root / "elsewhere")
    (host / THIS_PROCESS_PID / "status").write_text(host_nspid, encoding="utf-8")
    venue = this_process_in(root / "venue").parent
    (venue / "self" / "ns").mkdir(parents=True)
    (venue / "self" / "ns" / "pid").symlink_to("pid:[42]")
    with pinned_process_table(venue=venue, host=host):
        yield


def table_with_unreadable_pid(
    tmp_path: Path,
    *,
    nspid: str = "",
    name: str = "claude",
    status: str | None = None,
    uid_offset: int = 0,
) -> ProcessTable:
    host = usable_process_table(tmp_path / "host-proc", working_in=tmp_path / "elsewhere")
    blind = host / "21"
    blind.mkdir()
    (blind / "comm").write_text(f"{name}\n", encoding="utf-8")
    (blind / "status").write_text(
        status if status is not None else f"State:\tS\nThreads:\t1\n{nspid}", encoding="utf-8"
    )
    hidden = blind / "fd" / "0"
    hidden.parent.mkdir()
    hidden.symlink_to(tmp_path / "unknown")
    readlink = Path.readlink

    def gated_readlink(path: Path) -> Path:
        if path == hidden:
            raise PermissionError
        return readlink(path)

    with (
        pinned_process_table(venue=tmp_path / "absent", host=host),
        patch.object(Path, "readlink", gated_readlink),
        patch.object(process_table.os, "geteuid", return_value=blind.stat().st_uid + uid_offset),
    ):
        return process_table.read_process_table(exclude_ancestors=True)
