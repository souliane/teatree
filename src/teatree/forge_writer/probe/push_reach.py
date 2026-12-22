"""Which processes can read the factory's push credential, and whether the privileged git comes first on their PATH.

The guard behind the privileged git runs the system git on a fixed PATH (``TRUSTED_PATH``) as its child for its own
checks; that git starts its helpers (remote transport, credential helper) with the same PATH. Those processes are the
guard's own trusted chain. Identity is never read from a process's name or PATH, which it sets itself: the top of a
fixed-PATH run must BE the system git (its ``/proc/<pid>/exe``), and the process above it must have the privileged git
first on its PATH and be the guard itself: the launcher's interpreter (its exe link), started with the guard's leading
launch options and a launch environment whose only PYTHON record is the one the launcher sets. A git the guard replaced
itself with is judged like any other reader. Anything else that can read the credential without the privileged git first
stays red, a process re-parented to init included.
"""

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from teatree.box_probe.box_probe_rows import Row, State
from teatree.deploy_layout import PRIV_BIN_NAME
from teatree.utils.forge import PUSH_TOKEN_ENV

PUSH_REACH_CHECK = "forge-writer:push-reach"
PUSH_CREDENTIAL_VARIABLES = frozenset(PUSH_TOKEN_ENV.values())
CREDENTIAL_FILE = ".git-credentials"
PROCESS_TABLE = Path("/proc")
#: The PATH the guard execs the system git with: the same value as ``agent_sandbox.git_guard.TRUSTED_PATH`` (a test
#: pins the two together; forge_writer may not import agent_sandbox).
TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#: The system git the guard runs: ``agent_sandbox.git_guard_deployment.DEFAULT_REAL_GIT`` (pinned by a test).
REAL_GIT = "/usr/bin/git"
#: git's exec-path: it prepends it to the PATH of every program it starts, and its own binaries live there.
GIT_EXEC_DIR = "/usr/lib/git-core"
SYSTEM_GITS = frozenset({REAL_GIT, f"{GIT_EXEC_DIR}/git"})
GUARD_MODULE = "teatree.agent_sandbox.git_guard"
#: The interpreter ``priv-bin/git`` execs (a test pins it); its resolved path is the guard's exe link.
GUARD_LAUNCHER = "/opt/factory/venv/bin/python"
GUARD_LAUNCH_OPTIONS = ("-P", "-S", "-m", GUARD_MODULE)
#: The only PYTHON variable the wrapper leaves in the guard's environment.
GUARD_PYTHON_ENVIRONMENT = {"PYTHONPATH": "/src/src"}
#: The PYTHON records of the guard's launch environment, in order: exactly this one record.
GUARD_PYTHON_RECORDS = tuple(f"{name}={value}" for name, value in GUARD_PYTHON_ENVIRONMENT.items())
MAX_CHAIN_DEPTH = 16
#: ``/proc/<pid>/status`` states of a process that has exited (zombie, dead): it holds nothing any more.
ENDED_STATES = frozenset({"Z", "X"})
RUNNING_STATE = "R"
EXEC_REREADS = 20
EXEC_REREAD_PAUSE_SECONDS = 0.005


@dataclass(frozen=True, slots=True)
class Reader:
    pid: str
    command: str
    path: str
    home: str
    parent: str = ""
    exe: str = ""
    arguments: tuple[str, ...] = ()
    python_records: tuple[str, ...] | None = None


def _environment(process: Path) -> list[str]:
    """The ``NAME=value`` records of the process's environment, in the order the process holds them."""
    return [os.fsdecode(record) for record in (process / "environ").read_bytes().split(b"\0") if record]


def _variables(records: list[str]) -> dict[str, str]:
    return {name: value for name, _equals, value in (record.partition("=") for record in records)}


def _status_field(process: Path, name: str) -> str:
    line = next(
        line for line in (process / "status").read_text(encoding="utf-8").splitlines() if line.startswith(f"{name}:")
    )
    return line.split()[1]


def _owner_uid(process: Path) -> str:
    return _status_field(process, "Uid")


def _exe(process: Path) -> str:
    try:
        return str((process / "exe").readlink())
    except OSError:
        return ""


def _arguments(process: Path) -> tuple[str, ...]:
    try:
        return tuple(os.fsdecode(part) for part in (process / "cmdline").read_bytes().split(b"\0") if part)
    except OSError:
        return ()


def _parent(process: Path) -> str:
    try:
        return _status_field(process, "PPid")
    except (OSError, StopIteration, IndexError):
        return ""


def _text(process: Path, name: str) -> str:
    return (process / name).read_text(encoding="utf-8").strip()


def _state(process: Path) -> str:
    try:
        return _status_field(process, "State")
    except (OSError, StopIteration, IndexError):
        return ""


def _ended(process: Path) -> bool:
    """Gone from the table, or exited and only waiting for its parent to reap it (zombie or dead)."""
    return not process.exists() or _state(process) in ENDED_STATES


def _environment_unless_executing(process: Path, *, same_user: bool) -> list[str] | None:
    """The environment records, or None while a same-user process shows neither environment nor arguments.

    An exec usually finishes between the environment read and the arguments read, so an empty environment beside
    arguments is read once more.
    """
    records = _environment(process)
    if records or not same_user:
        return records
    return _environment(process) if _arguments(process) else None


def _read_settled(process: Path, *, same_user: bool) -> tuple[list[str], str]:
    """The records and name of a process past its exec; a same-user one that never settles raises TimeoutError.

    While a process replaces its program the kernel shows it an empty environment, or refuses it even to its own user.
    """
    for reread in range(EXEC_REREADS + 1):
        if reread:
            time.sleep(EXEC_REREAD_PAUSE_SECONDS)
        try:
            records = _environment_unless_executing(process, same_user=same_user)
        except PermissionError:
            if not (same_user and _state(process) == RUNNING_STATE):
                raise
            continue
        if records is not None:
            return records, _text(process, "comm")
    raise TimeoutError(process.name)


def readers(table: Path, home: Path) -> tuple[list[Reader], list[str], int, dict[str, Reader]]:
    """The credential readers, the unreadable processes, the count, and every process read (for ancestry)."""
    stored = home / CREDENTIAL_FILE
    owner = str(stored.stat().st_uid) if stored.is_file() else ""
    found: list[Reader] = []
    unreadable: list[str] = []
    every: dict[str, Reader] = {}
    processes = sorted(entry for entry in table.iterdir() if entry.name.isdecimal())
    for process in processes:
        same_user = False
        try:
            same_user = bool(owner) and _owner_uid(process) == owner
            records, command = _read_settled(process, same_user=same_user)
        except (OSError, StopIteration) as exc:
            # A process that ended between the listing and the read, or that has exited and waits to be reaped, has
            # nothing left to judge; only a living one that cannot be read leaves the answer open (another user's
            # process is not ours to read).
            if not _ended(process) and (same_user or not isinstance(exc, PermissionError)):
                unreadable.append(process.name)
            continue
        environment = _variables(records)
        reader = Reader(
            process.name,
            command,
            environment.get("PATH", ""),
            environment.get("HOME", ""),
            _parent(process),
            _exe(process),
            _arguments(process),
            tuple(record for record in records if record.startswith("PYTHON")),
        )
        every[process.name] = reader
        if same_user or not PUSH_CREDENTIAL_VARIABLES.isdisjoint(environment):
            found.append(reader)
    return found, unreadable, len(processes), every


def privileged_git_first(reader: Reader) -> bool:
    entries = [entry for entry in reader.path.split(os.pathsep) if entry]
    for index, entry in enumerate(entries):
        if shutil.which("git", path=entry):
            under_home = (bool(reader.home) and Path(ahead).is_relative_to(reader.home) for ahead in entries[:index])
            return Path(entry).name == PRIV_BIN_NAME and not any(under_home)
    return False


def _is_guard(process: Reader) -> bool:
    try:
        launcher = os.path.realpath(GUARD_LAUNCHER, strict=True)
    except OSError:
        return False
    return (
        process.exe == launcher
        and process.arguments[1 : 1 + len(GUARD_LAUNCH_OPTIONS)] == GUARD_LAUNCH_OPTIONS
        and process.python_records == GUARD_PYTHON_RECORDS
    )


def _on_fixed_path(path: str) -> bool:
    """Whether *path* is the guard's fixed PATH, once the exec-path git prepends for its own programs is set aside."""
    entries = path.split(os.pathsep)
    while entries and entries[0] == GIT_EXEC_DIR:
        entries.pop(0)
    return os.pathsep.join(entries) == TRUSTED_PATH


def system_binary(exe: str) -> bool:
    """Whether *exe* is one of the system gits, owned by root and writable by no one else."""
    if exe not in SYSTEM_GITS:
        return False
    try:
        status = Path(exe).stat()
    except OSError:
        return False
    return status.st_uid == 0 and not status.st_mode & 0o022


def in_trusted_git_chain(reader: Reader, processes: dict[str, Reader]) -> bool:
    """Whether *reader* is a system git the guard runs, or a program such a git started.

    Climbs the parents while they are on the fixed PATH (only git starts those, with its exec-path in front). The
    top of that run is judged by its exe link, never by its name or PATH: it must be a system git, and the process
    above it must have the privileged git first on PATH and be the guard itself. A missing parent, init, or a run
    deeper than :data:`MAX_CHAIN_DEPTH` is no chain.
    """
    if not _on_fixed_path(reader.path):
        return False
    current = reader
    for _ in range(MAX_CHAIN_DEPTH):
        parent = processes.get(current.parent)
        if parent is None or current.parent in {"", "0", "1"}:
            return False
        if not _on_fixed_path(parent.path):
            if not system_binary(current.exe) or not privileged_git_first(parent):
                return False
            return _is_guard(parent)
        current = parent
    return False


def push_reach_row(*, table: Path | None = None, home: Path | None = None) -> Row:
    found, unreadable, listed, processes = readers(table or PROCESS_TABLE, home or Path.home())
    if not listed:
        return Row(
            PUSH_REACH_CHECK,
            State.WARN,
            "the process table lists no process, so who can read the push credential is unknown",
        )
    without = [
        reader for reader in found if not privileged_git_first(reader) and not in_trusted_git_chain(reader, processes)
    ]
    if without:
        named = ", ".join(f"{reader.pid} ({reader.command})" for reader in without)
        return Row(
            PUSH_REACH_CHECK,
            State.RED,
            f"process {named} can read the push credential without the privileged git first on PATH",
        )
    if unreadable:
        return Row(PUSH_REACH_CHECK, State.WARN, f"process {', '.join(unreadable)} could not be inspected")
    return Row(
        PUSH_REACH_CHECK,
        State.OK,
        f"{len(found)} process(es) can read the push credential, each with the privileged git first on PATH",
    )
