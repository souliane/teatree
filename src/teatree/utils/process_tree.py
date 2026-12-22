"""What the kernel keeps of the processes above this one: owner, parent, and the environment each started with.

Only ever a reason to refuse: a process can rewrite its own environment and leave its tree, so nothing read here names
who a process is or which run it serves.
"""

import os
from dataclasses import dataclass
from pathlib import Path

PROC_ROOT = Path("/proc")
MAX_ANCESTRY_HOPS = 256


@dataclass(frozen=True, slots=True)
class Status:
    uid: int
    parent: int


def _status_fields(pid: int, proc_root: Path) -> dict[str, str] | None:
    try:
        lines = (proc_root / str(pid) / "status").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return dict(line.split(":", 1) for line in lines if ":" in line)


def process_status(pid: int, proc_root: Path) -> Status | None:
    """The real uid and the parent of *pid*, or ``None`` when its status cannot be read."""
    fields = _status_fields(pid, proc_root) or {}
    try:
        return Status(uid=int(fields["Uid"].split()[0]), parent=int(fields["PPid"]))
    except (KeyError, IndexError, ValueError):
        return None


def parent_pid(pid: int, proc_root: Path) -> int | None:
    fields = _status_fields(pid, proc_root) or {}
    return int(fields["PPid"]) if "PPid" in fields else None


def ancestry_carries(variable: str, proc_root: Path = PROC_ROOT) -> bool:
    """Whether this process or one above it of the same owner started with *variable*; what is not read counts as yes.

    A process of another owner keeps its environment from us, so the walk passes over it to its parent; pid 1 or a
    parent outside this pid namespace (``0``) is the top. An unreadable status, or an unreadable environment of a
    process we own, refuses.
    """
    marker, pid, own = f"{variable}=".encode(), os.getpid(), os.getuid()
    for _ in range(MAX_ANCESTRY_HOPS):
        if (status := process_status(pid, proc_root)) is None:
            return True
        if status.uid == own:
            try:
                environ = (proc_root / str(pid) / "environ").read_bytes()
            except OSError:
                return True
            if any(entry.startswith(marker) for entry in environ.split(b"\0")):
                return True
        if pid == 1 or status.parent == 0:
            return False
        pid = status.parent
    return True
