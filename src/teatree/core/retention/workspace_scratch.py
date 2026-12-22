"""The workspace root's scratch sweep: the shared guards of :class:`ScratchSweep`, aimed outside the ticket checkouts.

Agent runs leave probe files, scratch folders and pytest basetemp trees beside the clones.
They hold few bytes and many inodes, so a volume can run out of inodes with gigabytes free.
"""

import logging
import os
import shutil
from dataclasses import replace
from pathlib import Path

from teatree.config import clone_root, worktree_root
from teatree.core.cleanup.process_table import report_blind_once
from teatree.core.retention.liveness import normalized_spelling
from teatree.core.retention.scratch import ScratchSweep, ScratchSweepPlan
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

logger = logging.getLogger(__name__)

WORKSPACE_SCRATCH_RETENTION_DAYS = 3.0
#: One pass's deletions: each is a whole tree, so a backlog of thousands spreads over passes instead of one burst.
WORKSPACE_REMOVALS_PER_PASS = 200
_REMOVE_TIMEOUT_SECONDS = 120


def remove_at_low_priority(path: Path) -> bool:
    """Remove *path* from a niced, idle-IO child, so a backlog never starves the box's live work."""
    argv = [shutil.which("rm") or "rm", "-rf", "--", str(path)]
    if ionice := shutil.which("ionice"):
        argv = [ionice, "-c", "3", *argv]
    if nice := shutil.which("nice"):
        argv = [nice, "-n", "19", *argv]
    try:
        run_allowed_to_fail(argv, expected_codes=None, timeout=_REMOVE_TIMEOUT_SECONDS)
    except CommandFailedError:
        logger.warning("workspace scratch sweep: could not remove %s", path)
    return not path.exists() and not path.is_symlink()


def resolve_workspace_scratch_sweep() -> ScratchSweep:
    """Liveness comes from every pod working in the volume; the worktree root is never walked."""
    root = clone_root()
    checkouts = worktree_root()
    protected = {checkouts, *(parent for parent in checkouts.parents if root in parent.parents)}
    return ScratchSweep(
        root=root,
        retention_days=WORKSPACE_SCRATCH_RETENTION_DAYS,
        proc_root=Path("/", "proc"),
        keep_paths=frozenset(normalized_spelling(str(path)) for path in protected),
        volume_process_table=True,
        remove=remove_at_low_priority,
    )


def sweep_workspace_scratch(
    *,
    retention_days: float = WORKSPACE_SCRATCH_RETENTION_DAYS,
    apply: bool,
    deadline: float | None = None,
    start_after: str = "",
) -> ScratchSweepPlan:
    """Plan, or apply at most :data:`WORKSPACE_REMOVALS_PER_PASS` removals of, the workspace-root sweep."""
    if apply and os.environ.get(ROLE_SETTING) != Role.WORKER:
        # On a person's machine the workspace root holds their own untracked files, not agent scratch.
        refusal = "only the factory worker deletes workspace-root scratch — nothing is removed here"
        return ScratchSweepPlan(
            root=str(clone_root()), retention_days=retention_days, entries=(), probe_gap=refusal, refused=True
        )
    sweep = replace(
        resolve_workspace_scratch_sweep(),
        retention_days=retention_days,
        deadline=deadline,
        start_after=start_after,
        max_removals=WORKSPACE_REMOVALS_PER_PASS,
    )
    plan = sweep.apply() if apply else sweep.plan()
    if apply and plan.unsighted:
        report_blind_once("workspace-scratch", plan.probe_gap)
    return plan


__all__ = [
    "WORKSPACE_REMOVALS_PER_PASS",
    "remove_at_low_priority",
    "resolve_workspace_scratch_sweep",
    "sweep_workspace_scratch",
]
