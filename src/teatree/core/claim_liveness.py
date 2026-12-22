"""Is this process still EXECUTING a task claim? — the ORM-free decision layer.

A lapsed lease is evidence about the LEASE, not about the work. Under memory
pressure the headless runner's event loop stalls past its 900s lease while the agent is
still producing; every sweep that reads a lapsed lease as death then reclaims, fails, or
re-enqueues the row — and a SECOND agent starts on the same worktree while the first is
still executing, so one memory blip costs a run *plus* a full re-execution.

Two tiers of evidence, tried in order. The first is the :func:`driving` registry — a live
in-memory entry is a fact about the work, not an inference — but it answers ONLY for THIS
process: ``reclaim_orphaned_claims`` / ``reap_stale_claims`` run inside the per-loop
``loops_tick`` SUBPROCESS every tick spawns (:mod:`teatree.loops.deadlined_tick`), a
separate interpreter from the ``t3 worker`` process that actually drives headless work, so
the registry there is always empty. The second tier is the cross-process twin: the
persisted ``owner_driving_since`` timestamp (written once at drive-entry, cleared once at
drive-exit by :func:`~teatree.core.models.task_claim.drive_claim` — never renewed, so a
starved event loop that cannot heartbeat still recorded it before the stall began) trusted
only while its ``owner_pid`` is independently proven alive, since a bare pid alone is no
evidence at all (in a single-worker deployment it is trivially alive whether or not the
job it claimed still exists), and only while that pid's process started before the marker:
a restarted container hands its new main process the dead one's pid, so a process started
after the drive began is not the driver.

Both tiers answer only for the SAME process that recorded the evidence (in-process: this
interpreter; cross-process: the owner_pid's own process); an owner this cannot resolve
gets the lease-only verdict. So the guard can only ever WITHHOLD a reap it can prove
premature, never widen one.
"""

import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypedDict

from teatree.core.loop_lease_liveness import (
    namespace_is_attributable,
    namespace_is_proven,
    owner_pid_is_dead,
    pid_alive_probe,
    reader_pid_namespace,
)
from teatree.utils.singleton import ProcessStart

#: Task pks this process is executing right now, guarded because the sweeps run on the
#: ``loops`` executor thread while the drive runs on ``default``.
_driving: set[int] = set()
_driving_lock = threading.Lock()

#: The three columns :class:`ClaimOwner` reads, so a ``.values_list()`` caller cannot
#: silently omit one and hand the predicate a blank field that reads as an absent fact.
OWNER_COLUMNS = ("owner_pid", "owner_pid_namespace", "owner_driving_since")


class ClaimIdentity(TypedDict):
    claimed_by: str
    claimed_by_session: str
    claimed_at: datetime | None


class ReleasedClaim(TypedDict):
    """What every claim column holds once the claim is RELEASED.

    Each field is typed by its RELEASED value, not by the column's own type, because
    that is the whole content of the contract: a released claim has no active holder.
    """

    claimed_at: None
    claimed_by: str
    claimed_by_session: str
    lease_expires_at: None
    heartbeat_at: None
    owner_pid: None
    owner_pid_namespace: str
    owner_driving_since: None
    orphaned_claim: None


#: The ``.update()`` kwargs each compare-and-swap release splats, rather than re-enumerating
#: the fields per site. Hand-enumerated release sites are how a column added to the claim
#: gets omitted by some of them, leaving a dead owner's pid and drive marker on a row the next
#: holder then claims — precisely what :func:`owner_is_executing` reads as "still executing".
RELEASED_CLAIM: ReleasedClaim = {
    "claimed_at": None,
    "claimed_by": "",
    "claimed_by_session": "",
    "lease_expires_at": None,
    "heartbeat_at": None,
    "owner_pid": None,
    "owner_pid_namespace": "",
    "owner_driving_since": None,
    "orphaned_claim": None,
}

#: How long a cross-process ``owner_driving_since`` marker stays evidence.
#:
#: Unlike the sibling :data:`~teatree.core.loop_lease_liveness.UNVERIFIABLE_OWNER_GRACE`,
#: whose ``acquired_at`` IS a per-tick heartbeat, this marker is written ONCE at drive-entry
#: and never renewed — a starved event loop that cannot heartbeat is the whole case it
#: exists for. So it dates the drive rather than proving recent liveness, and the bound is
#: the longest a drive can legitimately last: twice ``LoopWatchdog``'s 24h default runtime
#: ceiling, past which the watchdog would itself have interrupted the run and
#: :func:`~teatree.core.models.task_claim.drive_claim`'s ``finally`` cleared the marker.
#: Unbounded, a ``finally`` skipped by a hard kill (SIGKILL, an OOM kill) pinned the row
#: CLAIMED forever as soon as the OS reused that pid for any long-lived process — an
#: unrecoverable stall, where the bounded worst case is one late reclaim the sweep retries.
DRIVE_MARKER_GRACE = timedelta(hours=48)
#: procfs truncates boot time and start ticks, so a start reads early; the slack absorbs small clock adjustments.
PID_START_SLACK = timedelta(seconds=2)


@dataclass(frozen=True, slots=True)
class ClaimOwner:
    """Which process holds a claim, and whether it is still driving it.

    ``owner_pid``/``owner_pid_namespace`` travel together because a bare pid is
    meaningless outside the namespace it was recorded in — each service in
    the deployment has its own, so the same integer names a different process, or
    none, depending on who reads it. ``owner_driving_since`` is the cross-process
    twin of the in-memory :func:`driving` registry — set once at
    drive-entry, cleared once at drive-exit, so a reader in a DIFFERENT process
    (the ``loops_tick`` subprocess) has evidence too, not just this one's own
    memory.
    """

    owner_pid: int | None = None
    owner_pid_namespace: str = ""
    owner_driving_since: datetime | None = None

    @classmethod
    def of(cls, holder: object) -> "ClaimOwner":
        """Build a claim owner from any row carrying :data:`OWNER_COLUMNS` (a ``Task``)."""
        return cls(
            owner_pid=getattr(holder, "owner_pid", None),
            owner_pid_namespace=getattr(holder, "owner_pid_namespace", "") or "",
            owner_driving_since=getattr(holder, "owner_driving_since", None),
        )

    def is_this_process(self) -> bool:
        return self.owner_pid == os.getpid() and namespace_is_attributable(self.owner_pid_namespace)

    def within_drive_grace(self, now: datetime) -> bool:
        """Whether this owner's drive marker is recent enough to still be evidence.

        An absent marker is not within grace: no marker is no evidence, the same verdict
        it had before the bound existed.
        """
        if self.owner_driving_since is None:
            return False
        return self.owner_driving_since + DRIVE_MARKER_GRACE > now

    def pid_reused_since_drive(self) -> bool:
        """Whether the process now holding ``owner_pid`` started after the drive began, so it is not the driver."""
        if self.owner_pid is None or self.owner_driving_since is None:
            return False
        started_at = ProcessStart.of(self.owner_pid)
        return started_at is not None and started_at > self.owner_driving_since + PID_START_SLACK


def current_owner() -> tuple[int, str]:
    """This process's ``(pid, pid namespace)`` — the identity every claim write records."""
    return os.getpid(), reader_pid_namespace()


@contextmanager
def driving(task_pk: int) -> Generator[None]:
    """Mark *task_pk* as executing in this process for the duration of the block.

    Entered around the whole in-process execution of a task, so a sweep on a sibling
    executor thread can tell a stalled run from a dead one. It exits on every path, so a
    crash releases the row to the ordinary lease-expiry recovery rather than pinning it.
    """
    with _driving_lock:
        _driving.add(task_pk)
    try:
        yield
    finally:
        with _driving_lock:
            _driving.discard(task_pk)


def reset_driving_registry() -> None:
    """Empty the registry — test-only, wired into the conftest autouse roster.

    A leaked pk-keyed entry makes a later test's task with the same pk read as executing
    and silently withholds a reap that test asserts is taken.
    """
    with _driving_lock:
        _driving.clear()


def owner_is_executing(owner: ClaimOwner, task_pk: int, *, now: datetime) -> bool:
    """Whether the owner *owner* describes is still executing the claim on *task_pk*.

    Two tiers, tried in order. Tier one, SAME process: the recorded owner IS this
    process (pid + attributable namespace) AND this process is inside :func:`driving`
    for that task — a fact, read from this interpreter's own memory, not an inference.
    Registry membership is released by a ``finally``, so it needs no time bound.

    Tier two, A DIFFERENT process: the recorded owner's namespace is
    attributable but the pid is NOT this process's own (the ``loops_tick`` subprocess
    case, where tier one is always empty). Trusts ``owner.owner_driving_since`` only
    while it is within :data:`DRIVE_MARKER_GRACE` AND ``owner.owner_pid`` is independently
    proven alive via :func:`~teatree.core.loop_lease_liveness.pid_alive_probe`. Neither
    half stands alone: a bare pid is trivially alive in a single-worker deployment whether
    or not the job it claimed still exists, and a bare marker cannot self-clear on a hard
    crash — which is also why it is bounded, since a kill that skips the ``finally`` leaves
    a marker that would otherwise pin the row for as long as the OS keeps that pid in use.

    Everything else is ``False``: an unattributable namespace, no recorded pid, no
    ``owner_driving_since``, a marker past its grace, a provably dead pid, or a pid whose
    process started after the marker (the pid was reused). That leaves the caller on the
    lease-only verdict rather than holding a row it cannot prove is alive — so this guard
    can only ever WITHHOLD a reap it can prove premature.
    """
    if owner.is_this_process():
        with _driving_lock:
            return task_pk in _driving
    if owner.owner_pid is None or not namespace_is_attributable(owner.owner_pid_namespace):
        return False
    if not owner.within_drive_grace(now):
        return False
    probe = pid_alive_probe()
    return probe is not None and probe(owner.owner_pid) and not owner.pid_reused_since_drive()


def executing_owner_reason(owner: ClaimOwner) -> str:
    """Why a sweep withheld its reap — worded identically by every consumer."""
    return f"pid {owner.owner_pid} is still executing it (the lease lapsed, the run did not)"


def holder_confirmed_dead(owner: ClaimOwner) -> bool:
    """Whether *owner*'s process is POSITIVELY proven dead — for a caller that must not guess.

    The opposite bias from :func:`owner_is_executing`: that predicate WITHHOLDS a reap it
    cannot prove premature, so ``False`` means "dead OR indeterminate" and errs toward
    releasing. This predicate requires positive proof of death before a caller may release a
    THIRD PARTY's claim with no lease-expiry sweep backstopping it (a third-party
    ``Task.fail()`` and the terminal-task occupancy self-heal it must agree with) — so "not
    confirmed dead" means "keep the claim", the opposite bias.

    Requires the namespace to be PROVEN this reader's own (:func:`namespace_is_proven`, the
    strict sibling of :func:`namespace_is_attributable` used above) — an unproven namespace
    makes the pid no evidence at all, never a false "dead". Only then does the pid itself
    have to positively fail the liveness probe (:func:`owner_pid_is_dead`); a null pid or an
    unavailable probe is indeterminate, not proof.
    """
    return namespace_is_proven(owner.owner_pid_namespace) and owner_pid_is_dead(owner.owner_pid)
