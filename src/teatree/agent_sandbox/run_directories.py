"""Each run's folder under the run sockets directory, named by the run: the one place that names them.

The run's pod mounts its own folder alone (the Job carries the run name), so a run never sees another run's runner
socket. Standard library and the stdlib-only demand module: the worker's start makes the directory and removes no run
folder, since a run's pod can outlive the worker that placed it. A runner hands its folder back to the account runs
and the worker share when its run ends, and the worker removes handed-back folders once it has read them.
"""

import os
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from teatree.agent_sandbox.demand import run_sockets_root

RUN_NAME_PREFIX = "agent-run-"
RUN_NAME = re.compile(rf"{RUN_NAME_PREFIX}[0-9a-f]{{8}}")
#: How long a handed-back folder stays: the worker reads a job's result there after the run's pod is gone.
FINISHED_KEEP_SECONDS = 3600.0


def new_run_name() -> str:
    return f"{RUN_NAME_PREFIX}{secrets.token_hex(4)}"


def run_directory(root: Path, run_name: str) -> Path:
    if not RUN_NAME.fullmatch(run_name):
        msg = f"{run_name!r} is not a run name"
        raise ValueError(msg)
    return root / run_name


def remove(directory: Path) -> str:
    """Why the folder is still there, or nothing once it is gone."""
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"run directory {directory} could not be removed: {exc}"
    return ""


def hand_back(directory: Path, uid: int, gid: int) -> str:
    """Why the finished run's folder is still the runner's, or nothing once *uid* owns it and may remove it."""
    try:
        os.chown(directory, uid, gid, follow_symlinks=False)
    except OSError as exc:
        return f"run directory {directory} could not be handed back: {exc}"
    return ""


def sweep_finished(root: Path, *, now: float | None = None) -> list[str]:
    """Remove the run folders handed back to this account over :data:`FINISHED_KEEP_SECONDS` ago; why any stayed."""
    cutoff = (time.time() if now is None else now) - FINISHED_KEEP_SECONDS
    try:
        entries = sorted(root.iterdir()) if root.is_dir() else []
    except OSError as exc:
        return [f"run directory {root} could not be read: {exc}"]
    left: list[str] = []
    for entry in entries:
        try:
            status = entry.lstat()
        except OSError:
            continue
        handed_back = stat.S_ISDIR(status.st_mode) and status.st_uid == os.getuid()
        finished = handed_back and max(status.st_mtime, status.st_ctime) < cutoff
        if RUN_NAME.fullmatch(entry.name) and finished and (reason := remove(entry)):
            left.append(reason)
    return left


def prepare(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case [directory]:
            prepare(Path(directory))
            return 0
        case []:
            prepare(run_sockets_root(os.environ))
            return 0
        case _:
            sys.stderr.write("usage: python -m teatree.agent_sandbox.run_directories [<run sockets directory>]\n")
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
