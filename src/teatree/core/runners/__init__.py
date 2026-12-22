"""Transition runners — composed work executed by ``@task`` workers.

Each runner performs the out-of-transaction work for a specific lifecycle
transition. Workers enqueue at transition time, claim via
``select_for_update()``, and on success call the next transition to advance
the ticket or worktree.

See BLUEPRINT.md §4 for the invariant and §4.1 for the per-transition map.
"""

from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.runners.provision import WorktreeProvisioner
from teatree.core.runners.retro import RetroPhaseMarker
from teatree.core.runners.ship import ShipExecutor
from teatree.core.runners.ship_take_back import take_back_when_refused
from teatree.core.runners.teardown import WorktreeTeardown
from teatree.core.runners.worktree_provision import WorktreeProvisionRunner, heal_missing_provisioned_db
from teatree.core.runners.worktree_start import WorktreeStartRunner
from teatree.core.runners.worktree_teardown import WorktreeTeardownRunner
from teatree.core.runners.worktree_verify import WorktreeVerifyRunner

__all__ = [
    "RetroPhaseMarker",
    "RunnerBase",
    "RunnerResult",
    "ShipExecutor",
    "WorktreeProvisionRunner",
    "WorktreeProvisioner",
    "WorktreeStartRunner",
    "WorktreeTeardown",
    "WorktreeTeardownRunner",
    "WorktreeVerifyRunner",
    "heal_missing_provisioned_db",
    "take_back_when_refused",
]
