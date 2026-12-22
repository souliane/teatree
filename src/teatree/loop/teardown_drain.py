"""The finished tickets' teardown backlog the artifact sweep drains, faster while the disk sits under its target."""

import logging

from teatree.core.cleanup.reclaim_pressure import DISK_FREE_TARGET_GB, below_target
from teatree.core.cleanup.stale_items import StaleKind, record_left
from teatree.core.tasks import TeardownDispatch
from teatree.loop.dispatch import ActionPayload
from teatree.loop.mechanical_plan import FreePlan

logger = logging.getLogger(__name__)


def under_disk_target(payload: ActionPayload) -> bool:
    free = payload.get("free_gb")
    return below_target(free_gb=float(free) if isinstance(free, int | float) else None, target_gb=DISK_FREE_TARGET_GB)


def drain_teardown_backlog(plan: FreePlan, *, under_disk_pressure: bool) -> None:
    try:
        queued = TeardownDispatch.drain_terminal_backlog(under_disk_pressure=under_disk_pressure)
    except Exception:
        logger.exception("sweep_artifacts: teardown drain failed — swallowed")
        plan.steps.append("SKIP terminal-ticket teardown drain — the teardown drain failed (see logs)")
        return
    mode = " (disk under its target: no batch limit, shorter cool-down)" if under_disk_pressure else ""
    plan.steps.append(f"DRAIN terminal tickets' leftover worktrees: queued {len(queued)} teardown(s){mode}")
    left = TeardownDispatch.backlog(under_disk_pressure=under_disk_pressure)
    record_left(StaleKind.FINISHED_TICKET, [f"ticket {pk}" for pk in left])
