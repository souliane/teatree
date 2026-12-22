"""The one process table every "is anything working in here?" guard reads.

A reaper that deletes what no process is using needs to see the processes that matter,
and the venue decides whether it can. The loop tick runs inside ``teatree-worker``,
which has its own PID namespace: ``/proc`` there lists the container's own handful of
processes and none of the host agents whose working directory is the very checkout under
consideration. A guard reading ``/proc`` from there answers "nobody is inside" for every
directory on the box. So the host's table is bind-mounted read-only at
:data:`_HOST_PROC_ROOT`, and a containerised caller that cannot reach it gets
:attr:`ProcessTable.usable` ``False`` rather than an empty answer. What a consumer does
with that is its own decision, and the two consumers here differ on purpose: the venv
reaper refuses outright, because absence of a live process is the whole of its authority
to delete; :mod:`teatree.core.cleanup.cleanup_liveness` carries several independent
guards and its CWD signal only ever widens them.

A Kubernetes pod has no host table to mount. There the answer is this pod's own table, the live-run records and a
fresh table from every peer pod an overlay names as sharing the checkouts (:mod:`~teatree.core.cleanup.peer_tables`);
a peer that does not answer refuses the read, never reading as an empty pod.

**Read the links, never resolve them.** ``/proc/<pid>/cwd`` under a host bind
mount is a symlink into the HOST's namespace, so resolving it against the
container's root answers about a path that need not exist here — measurably "0
resolved" for a guard that is working fine. Every path below is the raw
``readlink`` string, compared as a path and never resolved.

**The QUERY is the opposite, and the asymmetry is the point.** A kernel
``readlink`` is already canonical in the namespace that produced it, so a caller
asking about a SYMLINKED spelling of that same directory never matches it — and
:func:`~teatree.core.cleanup.checkout_registry.one_spelling_each` hands the
reapers whichever spelling sorts first, which is routinely the link, so a
checkout in use could read as free. :meth:`ProcessTable.holds` therefore matches the query under both its
raw and its resolved spelling. That can only ever WIDEN the keep-set, so it can
never itself authorise a deletion.

**This process is never its own witness.** Eviction opens a directory descriptor on
the very tree it is about to delete and holds it across this read, so folding this
pid's ``fd`` entries in answers "a live process is working inside the checkout" for
every candidate — a guard stop that reads as correct while the pass reclaims nothing.
The pid to drop comes from ``<root>/self``, which the procfs instance resolves in ITS
OWN namespace: a container reading the host's bind mount gets its HOST pid there,
where ``os.getpid()`` would name a different process entirely. A table that will not
say which process this is cannot separate our descriptors from anyone else's, so it
is refused rather than believed.

An individual pid declining to answer is NOT what makes the table unusable:
``fd``, ``map_files`` and ``cwd`` sit behind ``ptrace_may_access``, which demands the
pid's own uid AND gid, so on a shared box the other credentials' processes never
answer — and a table that demanded every
answer would refuse forever, taking the artifact pass, the ``clean-all`` liveness
guard and the worktree GC down with it. What is decisive is *no* pid answering: a
table listing processes none of which will speak is exactly the blind case, and it
is reported as such. :func:`~teatree.core.retention.liveness.held_paths` pools that
blindness probe-wide for the scratch sweep, whose refusal costs one deferred file;
the two counts are read apart here, where a refusal costs the whole reclaim.

"""

import logging
import os
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import NamedTuple

from teatree.core import overlay_loader
from teatree.core.cleanup import peer_tables
from teatree.core.factory.report import ReportKind, report
from teatree.core.live_runs import checkouts_of_runs
from teatree.core.retention.liveness import held_paths, normalized_spelling
from teatree.paths import CanonicalDBFromWorktreeError, UnverifiedCanonicalDbAccessError
from teatree.utils import host_os

logger = logging.getLogger(__name__)

#: The host's process table as bind-mounted into a container (the compose file).
_HOST_PROC_ROOT = Path("/host-proc")

#: This venue's own table. Authoritative only when the venue IS the host.
_OWN_PROC_ROOT = host_os.PROC_ROOT

_CONTAINER_MARKERS = host_os.CONTAINER_MARKERS
_NON_DUMPABLE_AGENTS = frozenset({"gpg-agent", "sshd-session", "ssh-agent", "scdaemon", "keyboxd", "dirmngr"})


@dataclass(frozen=True, slots=True)
class ProcessTable:
    """Where live processes are placed on disk, and whether that answer can be trusted."""

    paths: frozenset[Path]
    source: str
    gaps: tuple[str, ...] = ()
    eviction_gaps: tuple[str, ...] = ()
    host_namespace_gaps: tuple[str, ...] = ()
    #: Which checkouts live runs stand in is unknown, so none may be taken for free.
    runs_unknown: bool = False

    @property
    def usable(self) -> bool:
        """True iff the table was read from a source covering every process that can reach the shared checkouts."""
        return bool(self.source)

    def refuse_reason(self) -> str:
        """Why this table may not authorise a deletion, or ``""`` when it may.

        The one phrasing both destructive consumers refuse with, so a refusal
        reads the same wherever it surfaces.
        """
        if self.usable:
            return ""
        return "; ".join(self.gaps) or "the process table could not be read"

    def eviction_refuse_reason(self, *, nested_writer: bool = False) -> str:
        gaps = self.eviction_gaps
        if nested_writer:
            gaps = tuple(gap for gap in gaps if gap not in self.host_namespace_gaps)
        return self.refuse_reason() or "; ".join(gaps)

    @classmethod
    def of_this_pod(cls) -> "ProcessTable":
        """This pod's own processes alone — what a pod publishes to the readers that share its volume."""
        if (root := venue_proc_root()) is None:
            return cls(frozenset(), "", ("this pod's process table is unavailable",))
        return _table_in(root, exclude_ancestors=False, with_runs=False)

    def holds(self, directory: Path) -> bool:
        """True iff a live process is working in *directory* or running from inside it."""
        return self.runs_unknown or any(
            path == spelling or spelling in path.parents
            for spelling in _query_spellings(directory)
            for path in self.paths
        )


@cache
def report_blind_once(lane: str, reason: str) -> None:
    """Once per process and lane: every pass refuses the same way until the host table is readable here."""
    logger.error("%s cannot run: %s", lane, reason)
    report(ReportKind.RECLAIM_UNSIGHTED, subject=lane)


def _query_spellings(directory: Path) -> tuple[Path, ...]:
    """*directory* as written and as resolved — an unresolvable path stays as written."""
    try:
        resolved = directory.resolve()
    except OSError:
        return (directory,)
    return (directory,) if resolved == directory else (directory, resolved)


def running_in_a_container() -> bool:
    return _container_status() is True


def _container_status() -> bool | None:
    return host_os.container_status(_CONTAINER_MARKERS, proc_root=_OWN_PROC_ROOT)


def _pid_dirs(root: Path) -> list[Path]:
    try:
        return [entry for entry in root.iterdir() if entry.name.isdigit()]
    except OSError:
        return []


def venue_proc_root() -> Path | None:
    """THIS namespace's own table — the only pids a caller here may signal by number.

    A pid read from :data:`_HOST_PROC_ROOT` is numbered in the host's namespace, so
    signalling it from a container reaches whichever local process happens to hold that
    number. Anything that acts on a pid asks here; anything that merely reports asks
    :func:`host_proc_root`.
    """
    return _OWN_PROC_ROOT if _pid_dirs(_OWN_PROC_ROOT) else None


def current_pid_namespace() -> str:
    root = venue_proc_root()
    return "" if root is None else host_os.pid_namespace_of(root / "self")


def pid_namespace_depth(pid_dir: Path) -> int:
    return len(namespace_pids(pid_dir))


def namespace_pids(pid_dir: Path) -> tuple[str, ...]:
    try:
        status = (pid_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    for line in status.splitlines():
        if line.startswith("NSpid:"):
            return tuple(line.split()[1:])
    return ()


def nested_pid_namespace() -> str:
    root, _ = host_proc_root()
    if root is None or pid_namespace_depth(root / "self") <= 1:
        return ""
    return current_pid_namespace()


def host_proc_root() -> tuple[Path | None, str]:
    """The table to read and why — ``(None, reason)`` when no source covers the host."""
    if _pid_dirs(_HOST_PROC_ROOT):
        return _HOST_PROC_ROOT, ""
    container = _container_status()
    if container is None:
        return None, f"container identity could not be determined and no host process table at {_HOST_PROC_ROOT}"
    if container:
        return None, (
            f"containerised with no host process table at {_HOST_PROC_ROOT} — "
            f"{_OWN_PROC_ROOT} lists this container's namespace only, so a process working "
            "in a checkout on the host would read as absent"
        )
    if _pid_dirs(_OWN_PROC_ROOT):
        return _OWN_PROC_ROOT, ""
    return None, f"no readable process table at {_OWN_PROC_ROOT}"


def read_process_table(*, exclude_ancestors: bool = False, venue_only: bool = False) -> ProcessTable:
    """Read the host table, or this venue's table when explicitly requested.

    A pod has no host table, so it answers from its own processes and the tables its peers publish; a reader that
    leaves its ancestors out has no such answer, because ancestry does not cross a PID namespace.
    """
    if venue_only:
        root = venue_proc_root()
        refusal = "this venue's process table is unavailable"
    else:
        root, refusal = host_proc_root()
    if root is None:
        if not (venue_only or exclude_ancestors) and _container_status() is not False:
            return _pod_table(refusal)
        return ProcessTable(frozenset(), "", (refusal,))
    return _table_in(root, exclude_ancestors=exclude_ancestors)


def _pod_table(host_refusal: str) -> ProcessTable:
    try:
        peers = _peer_pods()
    except Exception as exc:  # noqa: BLE001 — an overlay answers the roster, and what it cannot say refuses
        return ProcessTable(
            frozenset(), "", (host_refusal, f"the pod roster could not be read ({type(exc).__name__}: {exc})")
        )
    if peers is None:
        return ProcessTable(frozenset(), "", (host_refusal,))
    if (root := venue_proc_root()) is None:
        return ProcessTable(frozenset(), "", (host_refusal, "this pod's process table is unavailable"))
    own = _table_in(root, exclude_ancestors=False)
    if not own.usable:
        return own
    reading = peer_tables.read_fresh(peers)
    if reading.refusals:
        return ProcessTable(frozenset(), "", reading.refusals)
    return replace(
        own,
        paths=own.paths.union(Path(path) for table in reading.tables for path in table.paths),
        source=f"{own.source} + {len(reading.tables)} peer table(s)",
        gaps=(*own.gaps, *(f"pod {table.pod}: {gap}" for table in reading.tables for gap in table.gaps)),
        eviction_gaps=(
            *own.eviction_gaps,
            *(f"pod {table.pod}: {gap}" for table in reading.tables for gap in table.eviction_gaps),
        ),
    )


def _peer_pods() -> tuple[str, ...] | None:
    """The pods whose processes may hold a checkout, or ``None`` when no overlay names this venue a pod."""
    answers = [
        answer
        for overlay in overlay_loader.get_all_overlays().values()
        if (hook := overlay.process_table_peers) is not None and (answer := hook()) is not None
    ]
    return tuple(sorted({pod for answer in answers for pod in answer})) if answers else None


def _table_in(root: Path, *, exclude_ancestors: bool, with_runs: bool = True) -> ProcessTable:
    own_pid = _own_pid_in(root)
    if own_pid is None:
        return ProcessTable(frozenset(), "", (f"{root} would not say which process this is",))
    ancestors = _ancestor_pids(root, own_pid) if exclude_ancestors else frozenset()
    view = held_paths(root, exclude_pid=own_pid, exclude_pids=ancestors)
    if not view.answered_pids:
        return ProcessTable(frozenset(), "", (view.unknowable_reason,))
    runs = _live_runs_seen(ancestors_left_out=exclude_ancestors) if with_runs else _LiveRunsSeen()
    # A run served inside a process holds no pid of its own, and that process may be one this table leaves out.
    paths = {Path(normalized_spelling(path)) for path in (*view.held, *map(str, runs.checkouts))}
    executables, executable_gaps, unreadable_executables = _executables(
        [pid for pid in _pid_dirs(root) if pid.name != own_pid and pid.name not in ancestors]
    )
    paths.update(executables)
    partial_gaps = (*runs.unread, *((view.unknowable_reason,) if view.unknowable_reason else ()))
    unreadable_pids = {pid for pid, _cause in view.unknowable_details} | set(unreadable_executables)
    eviction_gaps: list[str] = list(runs.unread)
    host_namespace_gaps: list[str] = []
    for pid in sorted(unreadable_pids):
        if _same_credentials_untolerated(root / pid):
            gap = f"pid {pid} ({_process_name(root / pid)}) is unreadable by this uid"
            eviction_gaps.append(gap)
            if pid_namespace_depth(root / pid) == 1:
                host_namespace_gaps.append(gap)
    return ProcessTable(
        frozenset(paths),
        str(root),
        (*partial_gaps, *executable_gaps),
        tuple(eviction_gaps),
        tuple(host_namespace_gaps),
        runs_unknown=bool(runs.unread),
    )


class _LiveRunsSeen(NamedTuple):
    checkouts: tuple[Path, ...] = ()
    unread: tuple[str, ...] = ()


def _live_runs_seen(*, ancestors_left_out: bool) -> _LiveRunsSeen:
    try:
        return _LiveRunsSeen(checkouts_of_runs(ancestors_left_out=ancestors_left_out))
    except (OSError, CanonicalDBFromWorktreeError, UnverifiedCanonicalDbAccessError) as exc:
        return _LiveRunsSeen(unread=(f"the live-run records could not be read ({exc})",))


def _own_pid_in(root: Path) -> str | None:
    """This process's pid as *root* numbers it — ``None`` when the table will not say."""
    try:
        return (root / "self").readlink().name
    except OSError:
        return None


def _same_credentials_untolerated(pid: Path) -> bool:
    try:
        if pid.stat().st_uid != os.geteuid():
            return False
        name = (pid / "comm").read_text(encoding="utf-8").strip()
        if name in _NON_DUMPABLE_AGENTS:
            return False
        status = (pid / "status").read_text(encoding="utf-8")
    except FileNotFoundError:
        return pid.exists()
    except OSError:
        return True
    lines = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    if any(gid != str(os.getegid()) for gid in lines.get("Gid", "").split()[:3]):
        return False
    return not (lines.get("State", "").strip().startswith("Z") and lines.get("Threads", "").strip() == "1")


def _process_name(pid: Path) -> str:
    try:
        return (pid / "comm").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


def _ancestor_pids(root: Path, own_pid: str) -> frozenset[str]:
    ancestors: set[str] = set()
    current = own_pid
    while True:
        try:
            parent = (root / current / "stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[1]
        except (OSError, IndexError):
            break
        if parent == "0" or parent in ancestors or parent == own_pid:
            break
        ancestors.add(parent)
        current = parent
    return frozenset(ancestors)


def _executables(pids: list[Path]) -> tuple[set[Path], tuple[str, ...], tuple[str, ...]]:
    executables: set[Path] = set()
    gaps: list[str] = []
    unreadable: list[str] = []
    for pid in pids:
        try:
            executable = (pid / "exe").readlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            gaps.append(f"pid {pid.name} executable could not be read ({exc.strerror or exc})")
            unreadable.append(pid.name)
            continue
        executables.add(Path(normalized_spelling(str(executable))))
    return executables, tuple(gaps), tuple(unreadable)


__all__ = [
    "ProcessTable",
    "current_pid_namespace",
    "host_proc_root",
    "namespace_pids",
    "nested_pid_namespace",
    "pid_namespace_depth",
    "read_process_table",
    "running_in_a_container",
    "venue_proc_root",
]
