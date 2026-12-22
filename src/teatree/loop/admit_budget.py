"""Orchestrate admit-budget sidecar — the read-only fan-out ceiling.

The reconciled ``wip=full`` fan-out keeps exactly ONE mutation
point: the ``claim_next_pending`` compare-and-swap (the boundary). The
``orchestrate_phase`` planner no longer claims; it computes a per-tick admit
*budget* (the clamped fan-out cap) and the tick persists it here, beside the
``tick-meta.json`` freshness sidecar (the established cross-process channel —
same shape as ``open-prs.json``). The live claimer (``loop_dispatch
claim-next``) reads it and refuses once the standing in-flight claimed WIP
hits the ceiling, so claimed ≡ spawned and the orphan window is eliminated.

Two halves cross the process boundary through one JSON file:

*   :func:`write_admit_budget` (tick side) — writes the
    ``orchestrate_admit_budget`` key + a ``…_written_at`` epoch. Last-writer-
    wins, idempotent per tick.
*   :func:`read_admit_budget` (claimer side) — returns the budget only when it
    is fresh (``written_at`` within ~2x the tick cadence); **fails open to
    UNCLAMPED** (returns ``None``) on absence, a missing/stale timestamp, a
    corrupt sidecar, or a non-int value. A dead loop's stale budget must never
    wrongly throttle live dispatch — absence is today's unclamped throughput.

The budget writer and the freshness writer merge their own keys through :func:`update_meta`.
Readers see a complete snapshot while another process publishes. An older observation cannot
replace a newer observation of the same fields.
"""

import fcntl
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from teatree.utils.durable_file import write_durably

logger = logging.getLogger(__name__)

#: The ``tick-meta.json`` sidecar is a free-form JSON object (freshness header,
#: cost chip, next-epoch, plus this module's budget keys) — an arbitrary JSON
#: mapping by contract, the same shape ``teatree.loop.dispatch`` types its
#: payloads with.
type TickMeta = dict[str, Any]

#: The sidecar JSON key carrying the per-tick admit ceiling. Absence means "no clamp
#: this tick" (unclamped).
BUDGET_KEY = "orchestrate_admit_budget"

#: Companion key: the epoch the budget was written, for the freshness TTL.
WRITTEN_AT_KEY = f"{BUDGET_KEY}_written_at"

#: A budget older than ``_TTL_CADENCE_MULTIPLIER`` * the tick cadence is
#: presumed written by a now-dead loop and is ignored (fail open to unclamped).
_TTL_CADENCE_MULTIPLIER = 2


def meta_path(statusline_path: Path) -> Path:
    """The shared sidecar beside the rendered status line."""
    return statusline_path.with_name("tick-meta.json")


def load_meta(path: Path, *, for_update: bool = False) -> TickMeta:
    """Read the sidecar. A writer must preserve a file it cannot open."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    except OSError:
        if for_update:
            raise
        return {}
    return data if isinstance(data, dict) else {}


def update_meta(path: Path, changes: TickMeta, *, timestamp_key: str) -> None:
    """Publish the observed fields together, preserving concurrent updates to other fields."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f".{path.name}.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        payload = load_meta(path, for_update=True)
        previous = payload.get(timestamp_key)
        if isinstance(previous, (int, float)) and changes[timestamp_key] < previous <= time.time():
            return
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            mode = os.fstat(lock.fileno()).st_mode
        payload.update(changes)
        write_durably(path, json.dumps(payload) + "\n", mode=mode & 0o777)


def write_admit_budget(budget: int, *, statusline_path: Path) -> None:
    """Publish the ceiling and the time it was observed in the shared tick metadata."""
    update_meta(
        meta_path(statusline_path),
        {BUDGET_KEY: int(budget), WRITTEN_AT_KEY: time.time()},
        timestamp_key=WRITTEN_AT_KEY,
    )


def read_admit_budget(*, statusline_path: Path, cadence_seconds: int) -> int | None:
    """Return the fresh admit budget, or ``None`` (UNCLAMPED) when unusable.

    Fails open to ``None`` — the unclamped answer — when:

    *   the sidecar is absent or corrupt,
    *   the budget key is missing or not an ``int``,
    *   the ``written_at`` timestamp is missing (cannot prove freshness),
    *   the budget is older than ``2 * cadence`` (a dead loop wrote it).

    A dead loop must never wrongly clamp live dispatch, so every uncertain
    case degrades to ``None`` (no clamp), never to a residual stale ceiling.
    """
    payload = load_meta(meta_path(statusline_path))
    raw_budget = payload.get(BUDGET_KEY)
    if not isinstance(raw_budget, int) or isinstance(raw_budget, bool):
        return None
    written_at = payload.get(WRITTEN_AT_KEY)
    if not isinstance(written_at, (int, float)) or isinstance(written_at, bool):
        return None
    ttl = _TTL_CADENCE_MULTIPLIER * max(60, int(cadence_seconds))
    if time.time() - float(written_at) > ttl:
        return None
    return raw_budget


__all__ = [
    "BUDGET_KEY",
    "WRITTEN_AT_KEY",
    "TickMeta",
    "load_meta",
    "meta_path",
    "read_admit_budget",
    "update_meta",
    "write_admit_budget",
]
