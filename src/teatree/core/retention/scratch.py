"""Agent-scratch retention sweep over a temp root.

A RAM-backed ``/tmp`` turns week-old agent scratch into permanent memory loss: a
busy box can hold gigabytes of stale scratch there, which the resource-pressure
ladder does not reach.

FAIL-CLOSED on every guard it cannot evaluate. A top-level entry under the root
is removable only when ALL of: no file ANYWHERE in its tree was touched inside
the retention window (not just the top-level entry's own mtime — a directory's
own mtime moves only when an entry is added/removed DIRECTLY inside it, so a
working tree whose deep content was written seconds ago still reads as stale by
that measure alone), owned by this uid, not held open by a live process the
probe can see — as an fd, a cwd, or an mmap (``map_files``), and not the bind
path of a live AF_UNIX socket (that pid's own ``<pid>/net/unix``, invisible to
any fd walk; never the bare ``proc_root/net/unix``, which is a magic symlink to
the READING process's ``self/net`` and so answers for the wrong namespace) —
not a git repository anywhere in its tree (a registered ``Worktree`` row OR an
ad-hoc clone the DB never learned about), and not protected by name. A guard
that cannot be answered keeps the entry with its reason recorded, so a read
failure is never laundered into a deletion — including when the open-file probe
(:mod:`~teatree.core.retention.liveness`) cannot see what some pid holds, whether
because its ``fd`` directory refuses the listing or because something inside it
does not resolve: those are one knowledge state, not an empty process table, and
either blinds the whole sweep rather than reporting nothing held.

A blinded sweep REFUSES rather than reporting a clean no-op. ``reclaimed 0.00
GB`` from a probe that could not look is indistinguishable from the same line on
an already-clean box, which is how a lane ships armed but inoperative. The ROOT's
own listing is held to that same standard: an unreadable one refuses, while a
merely absent one reports nothing resident because that is the truth about it.

The process table and the temp root must describe the SAME namespace or the
open-file guard is blind: ``root`` is what this venue writes through, and
``probe_root`` is that same directory's path in the namespace ``proc_root``
describes. The containerised deployment sweeps the host's ``/tmp`` through
``/host-tmp`` while reading the host process table through ``/host-proc``. When
no process table can be read at all the plan carries ``probe_gap`` and nothing
is removable — a sweep that cannot see holders removes nothing rather than
guessing.
"""

import logging
import os
import shutil
import time
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from django.utils import timezone

from teatree.core.cleanup.process_table import read_process_table
from teatree.core.retention.liveness import held_paths, normalized_spelling
from teatree.core.retention.scratch_guards import covers as _covers
from teatree.core.retention.scratch_guards import worktree_paths as _worktree_paths
from teatree.core.retention.scratch_tree import TreeStats, is_repository
from teatree.core.retention.scratch_tree import tree_stats as _tree_stats

logger = logging.getLogger(__name__)

_SECONDS_PER_DAY = 86400
_BYTES_PER_GIB = 1024**3
SCRATCH_RETENTION_DAYS = 3.0


# Never swept at any age. The X11/ICE sockets and the deploy flock are live
# rendezvous points whose absence breaks a running process; the statusline dir
# is aged by the resource ladder's own 2-day rule, and two owners of one path
# would race.
_PROTECTED_NAMES: frozenset[str] = frozenset(
    {
        ".ICE-unix",
        ".Test-unix",
        ".X11-unix",
        ".XIM-unix",
        ".font-unix",
        "claude-statusline",
        "teatree-deploy.lock",
    }
)
_PROTECTED_PREFIXES: tuple[str, ...] = ("systemd-private-", ".teatree-")

_HOST_TMP = Path("/host-tmp")
_HOST_PROC = Path("/host-proc")
_VENUE_TMP = Path("/tmp")  # noqa: S108 — auditing the temp root, not creating a temp file
_VENUE_PROC = Path("/proc")

# The same variable the compose mount source reads (``${FACTORY_HOST_TMP:-/tmp}``),
# forwarded into the container's own environment so this process can read the value too.
# The open-file guard compares candidate paths against what the HOST process table
# spells them as, so probe_root must name the host's real temp path — reading anything
# else (a hard-coded ``/tmp``) is wrong whenever the operator overrides the mount
# source.
_HOST_TMP_ENV = "FACTORY_HOST_TMP"


@dataclass(frozen=True, slots=True)
class ScratchEntry:
    """One top-level entry under the swept root, with the verdict that decided it."""

    path: str
    size_bytes: int
    age_days: float
    removable: bool
    reason: str

    @property
    def size_human(self) -> str:
        """Binary units — these are filesystem bytes, not docker's SI-reported ones."""
        size = float(self.size_bytes)
        for unit in ("B", "KiB", "MiB"):
            if size < 1024:  # noqa: PLR2004 — the unit step itself
                return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
            size /= 1024
        return f"{size:.1f}GiB"


@dataclass(frozen=True, slots=True)
class ScratchSweepPlan:
    """What a sweep would reclaim (or did), size-ranked, with every keep explained."""

    root: str
    retention_days: float
    entries: tuple[ScratchEntry, ...]
    probe_gap: str = ""
    applied: bool = False
    reclaimed_bytes: int = 0
    last_checked_path: str = ""
    checked_paths: tuple[str, ...] = ()
    kept_count: int | None = None
    refused: bool = False
    #: The refusal is the process table's: what live processes hold could not be told.
    unsighted: bool = False
    #: The pass checked entries up to :attr:`last_checked_path` and left the rest for the next one.
    stopped_early: bool = False
    """A read the sweep depends on FAILED, so it deleted nothing and says so.

    Distinct from a non-positive window, which is a deliberate no-op: a refusal is a
    read failure that must never degrade to a consumable ``reclaimed 0.00 GB`` line
    indistinguishable from a clean box.
    """

    @property
    def candidates(self) -> tuple[ScratchEntry, ...]:
        return tuple(entry for entry in self.entries if entry.removable)

    @property
    def candidate_bytes(self) -> int:
        return sum(entry.size_bytes for entry in self.candidates)

    @property
    def resident_bytes(self) -> int:
        return sum(entry.size_bytes for entry in self.entries)

    @property
    def summary(self) -> str:
        if self.refused and not self.entries:
            kept = f"{self.kept_count} entry(ies) kept" if self.kept_count is not None else "item count unavailable"
            head = f"{self.root}: REFUSED — {kept}; residency not measured"
        elif self.refused:
            head = (
                f"{self.root}: REFUSED — reclaimed nothing of "
                f"{self.resident_bytes / _BYTES_PER_GIB:.2f} GB resident "
                f"across {len(self.entries)} entry(ies)"
            )
        else:
            verb = "reclaimed" if self.applied else "would reclaim"
            freed = self.reclaimed_bytes if self.applied else self.candidate_bytes
            head = (
                f"{self.root}: {verb} {freed / _BYTES_PER_GIB:.2f} GB of "
                f"{self.resident_bytes / _BYTES_PER_GIB:.2f} GB resident "
                f"across {len(self.candidates)}/{len(self.entries)} entry(ies)"
            )
        return f"{head} — {self.probe_gap}" if self.probe_gap else head


def _remove(path: Path) -> bool:
    """Delete *path* (tree or single node) without following symlinks; False on failure."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError:
        logger.warning("scratch sweep: could not remove %s", path)
        return False
    return True


@dataclass(frozen=True, slots=True)
class ScratchSweep:
    """Plan and apply agent-scratch retention over one temp root.

    A window of zero or less would mark every entry stale, so it removes nothing:
    every entry is kept and the plan says why, rather than reporting a silent no-op.
    """

    root: Path
    retention_days: float
    proc_root: Path
    """REQUIRED — a default here is a seam that silently reads the live ``/proc``.

    Every caller already pairs the root with the table that can see its holders
    (:func:`resolve_scratch_sweep`); a defaulted one let a test construct a sweep
    whose verdict was a property of whatever else happened to be running.
    """

    probe_root: Path | None = None
    uid: int | None = None
    now: datetime | None = None
    deadline: float | None = None
    start_after: str = ""
    keep_paths: frozenset[str] = frozenset()
    #: Read liveness from the process table of every process that works in the shared volume, not one namespace's fds.
    volume_process_table: bool = False
    max_removals: int | None = None
    remove: Callable[[Path], bool] = _remove

    def plan(self) -> ScratchSweepPlan:
        """Classify every top-level entry under the root, size-ranked, touching nothing."""
        children, unlistable = self._children()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return ScratchSweepPlan(
                root=str(self.root),
                retention_days=self.retention_days,
                entries=(),
                kept_count=len(children),
                probe_gap="pass budget exhausted before scratch could be checked",
                refused=True,
            )
        if self.retention_days <= 0:
            off = f"retention window {self.retention_days}d is not positive"
            # The listing failure travels even here: the residency line is a claim
            # about the root either way, and 0.00 GB from an unseen root is false.
            return self._inert_plan(f"{off}; {unlistable}" if unlistable else off, children)
        if unlistable:
            return ScratchSweepPlan(
                root=str(self.root), retention_days=self.retention_days, entries=(), probe_gap=unlistable, refused=True
            )
        held, unsighted = self._held()  # the only liveness probe; apply() never re-runs it
        if unsighted:
            return self._inert_plan(unsighted, children, refused=True, unsighted=True)
        reserved = _worktree_paths()
        if reserved is None:
            return self._inert_plan("registered-worktree read failed — nothing is removable", children, refused=True)
        cutoff = self._cutoff()
        normalized_reserved = frozenset(normalized_spelling(path) for path in reserved)
        if self.start_after:
            start = bisect_right(children, Path(self.start_after))
            children = children[start:] + children[:start]
        entries = []
        for child in children:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                break
            entries.append(self._classify(child, cutoff=cutoff, held=held, reserved=normalized_reserved))
        deferred = len(children) - len(entries)
        return ScratchSweepPlan(
            root=str(self.root),
            retention_days=self.retention_days,
            entries=_ranked(entries),
            probe_gap=f"pass budget exhausted; {deferred} entry(ies) deferred" if deferred else "",
            last_checked_path=entries[-1].path if entries else "",
            checked_paths=tuple(entry.path for entry in entries),
            stopped_early=bool(deferred),
        )

    def _held(self) -> tuple[frozenset[str], str]:
        """Where live processes are, in one normalized spelling, or why that could not be read."""
        if self.volume_process_table:
            table = read_process_table()
            if refusal := table.eviction_refuse_reason():
                return frozenset(), f"process table unusable: {refusal} — nothing is removable"
            return frozenset(normalized_spelling(str(path)) for path in table.paths), ""
        view = held_paths(self.proc_root)
        if not view.sighted:
            return frozenset(), view.unsighted_gap(self.proc_root)
        return frozenset(normalized_spelling(path) for path in view.held), ""

    def apply(self) -> ScratchSweepPlan:
        """Re-plan against live state, then remove only what that fresh plan cleared.

        STALENESS is rechecked per entry below; LIVENESS is not — it is probed once,
        in ``plan()``. A process that opens a stale path between the plan and the
        unlink is invisible, and the mtime recheck cannot see a read-open. Left open
        deliberately: a second probe only narrows the window while looking
        like a close, and the real fixes — a lease over the root, or per-entry
        openat+flock — are a design decision. Unreachable while the lane ships off.
        """
        plan_deadline = time.monotonic() + (self.deadline - time.monotonic()) / 2 if self.deadline is not None else None
        plan = replace(self, deadline=plan_deadline).plan()
        if plan.refused:
            # Never the reclaimed-0.00-GB INFO line: a read failure reported as a clean
            # no-op is indistinguishable from an empty box.
            logger.warning("scratch sweep: refused under %s — %s", self.root, plan.probe_gap)
            return plan
        cutoff = self._cutoff()
        reclaimed = 0
        by_path = {entry.path: entry for entry in plan.entries}
        checked_paths = plan.checked_paths or tuple(entry.path for entry in plan.entries)
        processed = 0
        removed = 0
        stop = "pass budget exhausted"
        for entry in (by_path[path] for path in checked_paths):
            if self.deadline is not None and time.monotonic() >= self.deadline:
                break
            if self.max_removals is not None and removed >= self.max_removals:
                stop = f"removal cap of {self.max_removals} per pass reached"
                break
            if not entry.removable:
                processed += 1
                continue
            path = Path(entry.path)
            # Re-walk the WHOLE tree immediately before the unlink, not just the
            # top-level entry: the box provisions continuously, and a nested file
            # written since the plan is live work the top-level stat alone would
            # miss (the exact gap tree-wide staleness exists to close).
            stats = _tree_stats(path, deadline=self.deadline)
            if stats.newest_mtime is None and self.deadline is not None and time.monotonic() >= self.deadline:
                break
            processed += 1
            if stats.newest_mtime is None or stats.newest_mtime >= cutoff:
                continue
            if self.remove(path):
                reclaimed += entry.size_bytes
                removed += 1
        logger.info("scratch sweep: reclaimed %.2f GB under %s", reclaimed / _BYTES_PER_GIB, self.root)
        return ScratchSweepPlan(
            root=plan.root,
            retention_days=plan.retention_days,
            entries=plan.entries,
            probe_gap=(
                f"{stop}; {len(checked_paths) - processed} checked entry(ies) deferred; {plan.probe_gap}"
                if processed < len(checked_paths)
                else plan.probe_gap
            ),
            applied=True,
            reclaimed_bytes=reclaimed,
            last_checked_path=checked_paths[processed - 1] if processed else self.start_after,
            stopped_early=processed < len(checked_paths) or plan.stopped_early,
        )

    def _inert_plan(
        self, gap: str, children: list[Path], *, refused: bool = False, unsighted: bool = False
    ) -> ScratchSweepPlan:
        """A plan that removes nothing but still reports what is resident and why."""
        if refused and self.deadline is not None:
            return ScratchSweepPlan(
                root=str(self.root),
                retention_days=self.retention_days,
                entries=(),
                probe_gap=gap,
                kept_count=len(children),
                refused=True,
                unsighted=unsighted,
            )
        entries = []
        for child in children:
            if unwalked := self._unwalked_keep_reason(child):
                entries.append(ScratchEntry(str(child), size_bytes=0, age_days=0.0, removable=False, reason=unwalked))
                continue
            stats = _tree_stats(child, deadline=self.deadline)
            entries.append(
                ScratchEntry(
                    path=str(child),
                    size_bytes=stats.size_bytes,
                    age_days=self._age_days_from_mtime(stats.newest_mtime) or 0.0,
                    removable=False,
                    reason=gap,
                )
            )
        return ScratchSweepPlan(
            root=str(self.root),
            retention_days=self.retention_days,
            entries=_ranked(entries),
            probe_gap=gap,
            refused=refused,
            unsighted=unsighted,
        )

    def _children(self) -> tuple[list[Path], str]:
        """Top-level entries under the root, plus why the listing FAILED (``""`` when it did not).

        ONLY ``ENOENT`` is an absence: a root that is genuinely not there genuinely
        holds nothing. Every other errno is a root the sweep could not see INTO, and an
        empty entry list from one of those renders as ``0.00 GB of 0.00 GB`` — the line
        an already-clean box prints. So the failure travels with the listing and refuses
        the sweep, exactly as an unsighted probe one read site down does.
        """
        try:
            return sorted(self.root.iterdir()), ""
        except FileNotFoundError:
            return [], ""
        except OSError as error:
            logger.warning("scratch sweep: root %s is not listable (%s)", self.root, error)
            return [], f"sweep root {self.root} is not listable ({error.strerror or error}) — nothing is removable"

    def _cutoff(self) -> float:
        return self._clock().timestamp() - self.retention_days * _SECONDS_PER_DAY

    def _clock(self) -> datetime:
        return self.now or timezone.now()

    def _classify(
        self,
        child: Path,
        *,
        cutoff: float,
        held: frozenset[str],
        reserved: frozenset[str],
    ) -> ScratchEntry:
        if keep := self._unwalked_keep_reason(child):
            return ScratchEntry(path=str(child), size_bytes=0, age_days=0.0, removable=False, reason=keep)
        stats = _tree_stats(child, deadline=self.deadline)
        keep = self._keep_reason(child, stats=stats, cutoff=cutoff, held=held, reserved=reserved)
        return ScratchEntry(
            path=str(child),
            size_bytes=stats.size_bytes,
            age_days=self._age_days_from_mtime(stats.newest_mtime) or 0.0,
            removable=not keep,
            reason=keep or f"stale scratch older than {self.retention_days}d",
        )

    def _unwalked_keep_reason(self, child: Path) -> str:
        """A keep decided before walking, so a clone or a volume of checkouts is never walked to be kept."""
        if normalized_spelling(str(child)) in self.keep_paths:
            return "protected path"
        if child.is_mount():
            return "a mount point"
        return "holds a git repository" if is_repository(child) else ""

    def _keep_reason(
        self,
        child: Path,
        *,
        stats: TreeStats,
        cutoff: float,
        held: frozenset[str],
        reserved: frozenset[str],
    ) -> str:
        """Why *child* survives, or ``""`` when every guard cleared it."""
        if child.name in _PROTECTED_NAMES or child.name.startswith(_PROTECTED_PREFIXES):
            return "protected path"
        stale = self._staleness_reason(child, stats=stats, cutoff=cutoff)
        if stale:
            return stale
        if _covers(held, self._probe_path(child), nested_only=True):
            return "open by a live process"
        if _covers(reserved, normalized_spelling(str(child)), nested_only=False):
            return "holds a tracked worktree"
        if stats.holds_git_repo:
            return "holds a git repository"
        return ""

    def _staleness_reason(self, child: Path, *, stats: TreeStats, cutoff: float) -> str:
        """Why *child* is not provably stale scratch of this uid, or ``""``."""
        if stats.newest_mtime is None:
            return "unreadable — cannot prove it is stale"
        try:
            owner = child.lstat().st_uid
        except OSError:
            return "unreadable — cannot prove it is stale"
        expected = self.uid if self.uid is not None else os.getuid()
        if owner != expected:
            return f"owned by uid {owner}, not this one"
        if stats.newest_mtime >= cutoff:
            return f"younger than {self.retention_days}d"
        return ""

    def _probe_path(self, child: Path) -> str:
        """*child*'s path as the process table being read spells it, one normalized spelling.

        Both sides of the comparison go through ``normalized_spelling``, so a
        symlinked component anywhere above the entry cannot make a held path and
        its candidate compare unequal.
        """
        return normalized_spelling(str((self.probe_root or self.root) / child.name))

    def _age_days_from_mtime(self, mtime: float | None) -> float | None:
        """Age in days of *mtime* against the sweep's clock; ``None`` when unreadable."""
        if mtime is None:
            return None
        return (self._clock().timestamp() - mtime) / _SECONDS_PER_DAY


def _ranked(entries: list[ScratchEntry]) -> tuple[ScratchEntry, ...]:
    return tuple(sorted(entries, key=lambda entry: (-entry.size_bytes, entry.path)))


def resolve_scratch_sweep(configured: str = "") -> ScratchSweep:
    """A sweep whose root is paired with the process table that can see its holders.

    The host's temp root and its process table are mounted as a PAIR
    (``/host-tmp`` + ``/host-proc``), because sweeping one namespace's files while
    reading another's process table is exactly what blinds the open-file guard. So
    the container reaches the host's scratch only when BOTH are present, and an
    explicitly configured root that is not that host mount is swept against this
    venue's own ``/proc``. The host view's ``probe_root`` is read from
    ``FACTORY_HOST_TMP`` — the SAME variable the mount source is built from — so an
    operator override that moves the host mount source moves the guard's namespace
    with it; a stale ``/tmp`` here would blind the guard the moment the two diverge.
    A configured root UNDER the host mount is the host view too. Treating only the
    mount point itself as one sweeps host files against the CONTAINER's process
    table with no ``probe_root`` at all — the wrong table AND the wrong spelling,
    a double fail-open.

    The window is :data:`SCRATCH_RETENTION_DAYS` until the caller replaces it.
    """
    host_view = _HOST_TMP.is_dir() and _HOST_PROC.is_dir()
    root = Path(configured) if configured else (_HOST_TMP if host_view else _VENUE_TMP)
    if host_view and (root == _HOST_TMP or _HOST_TMP in root.parents):
        host_tmp = Path(os.environ.get(_HOST_TMP_ENV) or _VENUE_TMP)
        probe_root = host_tmp / root.relative_to(_HOST_TMP) if root != _HOST_TMP else host_tmp
        return ScratchSweep(
            root=root, retention_days=SCRATCH_RETENTION_DAYS, probe_root=probe_root, proc_root=_HOST_PROC
        )
    return ScratchSweep(root=root, retention_days=SCRATCH_RETENTION_DAYS, proc_root=_VENUE_PROC)


def sweep_scratch(
    *,
    configured_root: str = "",
    retention_days: float = SCRATCH_RETENTION_DAYS,
    apply: bool,
    deadline: float | None = None,
    start_after: str = "",
) -> ScratchSweepPlan:
    """Plan (or apply) the scratch retention sweep for the resolved root."""
    resolved = resolve_scratch_sweep(configured_root)
    sweep = replace(resolved, retention_days=retention_days, deadline=deadline, start_after=start_after)
    return sweep.apply() if apply else sweep.plan()


__all__ = [
    "SCRATCH_RETENTION_DAYS",
    "ScratchEntry",
    "ScratchSweep",
    "ScratchSweepPlan",
    "resolve_scratch_sweep",
    "sweep_scratch",
]
