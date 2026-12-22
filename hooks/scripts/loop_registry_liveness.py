"""Is a loop-registry entry's recorded owner still alive?

The registry stores a pid. The SessionStart election and the loop-driven Stop gates probe it.

Cold-import safe: stdlib only at module top, ``teatree`` imported lazily inside each
function, since hooks run under whatever interpreter the agent harness invokes.
"""

import sys

from hooks.scripts.loop_registry_path import OWNER_LOOP, read_loop_registry


def prune_dead_owner(registry: dict[str, dict]) -> dict[str, dict]:
    """Drop registry entries whose recorded owner pid is no longer alive.

    Reuses the existing ``teatree.utils.singleton.pid_alive`` primitive
    rather than re-implementing pid liveness — the locked design calls
    for preferring the existing singleton/pid mechanism. Imported lazily
    to keep this Django-free hook fast on the common path (mirrors the
    lazy ``teatree.skill_support.deps`` import in ``skill_names``).

    Fail-safe: hooks run under whatever interpreter the agent
    harness invokes; ``teatree`` importability is NOT guaranteed there.
    When the import fails we cannot confirm any owner pid is alive, so
    we treat loop ownership as unknown (empty registry) rather than crash
    the session. A ``Stop`` hook must be crash-proof by contract.

    A recorded ``pid_namespace`` is deliberately NOT consulted here.
    Keeping an entry this reader cannot attribute would be permanent: nothing
    behind this file expires a record — no TTL, no reaper, and only the owning
    session's own SessionEnd deletes one — and a restarted container never
    returns to its old namespace, so :func:`session_owns_loop` and
    ``session_drives_loop`` would read a dead foreign owner forever, retiring
    the Stop gates for every session on the box. An unknown-owner keep is
    conservative only where something else can eventually say NO.
    """
    try:
        from teatree.utils.singleton import pid_alive
    except ImportError as exc:
        print(  # noqa: T201 — hook stderr is the module's logging channel
            f"[hook_router] loop owner prune skipped: teatree unavailable ({exc})",
            file=sys.stderr,
        )
        return {}

    return {
        name: entry
        for name, entry in registry.items()
        if isinstance(entry, dict) and pid_alive(int(entry.get("pid", 0) or 0))
    }


def session_drives_loop(session_id: str) -> bool:
    """True when this session is (or is the one expected to become) the loop driver.

    The single signal the loop-driven Stop gates (inline-question, completion-claim,
    standing-goal) share to decide "is this an autonomous/loop-driven turn vs an
    attended interactive one". Reuses the existing pid-anchored tick-owner
    registry (``OWNER_LOOP`` / ``prune_dead_owner``) — no new ownership
    primitive. A session drives the loop when EITHER:

    - it already owns the live tick-owner record (the autonomous loop runner), OR
    - there is currently NO live owner anywhere (bootstrap / fresh machine /
        dead-owner prune). A no-owner session is the one expected to claim the
        loop slot at its next SessionStart, so it must still be treated as a driver.

    It does NOT drive the loop only when a *different* live session owns the
    tick: that is the attended, non-owner interactive session the user is
    actually reading, so neither gate should fire there.

    DEGRADATION CONTRACT — FAIL SAFE (keep the gates firing): when ownership is
    unknown/unreadable the substrate already biases to "no owner" — a missing or
    corrupt registry makes ``read_loop_registry`` return ``{}``, and an
    unimportable ``teatree`` makes ``prune_dead_owner`` return ``{}``. Both land
    in the no-owner branch, so an unreadable signal yields ``True`` (driver) and
    both gates keep enforcing. An empty ``session_id`` is likewise treated as a
    driver here; the callers apply their own ``session_id`` exemptions.
    """
    if not session_id:
        return True
    owner = prune_dead_owner(read_loop_registry()).get(OWNER_LOOP)
    if owner is None:
        return True
    return owner.get("session_id") == session_id


def session_owns_loop(session_id: str) -> bool:
    """Whether *session_id* is the live owner of the host's loop slot — a read, never a claim."""
    owner = prune_dead_owner(read_loop_registry()).get(OWNER_LOOP)
    return owner is not None and owner.get("session_id") == session_id
