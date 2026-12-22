"""DSLR snapshot retention — which snapshots are stale, and deleting them.

The retention pass the ``clean-all`` reaper runs, split from the sibling
``dslr`` module (discovery / restore / environment setup for a provisioning
import). Selection (:func:`stale_dslr_snapshots`) and deletion
(:func:`prune_dslr_snapshots`) share one implementation so ``--dry-run``
previews exactly what a live run would remove.
"""

import sys

from teatree.utils import run
from teatree.utils.django_db.dslr import find_dslr_cmd, parse_dslr_snapshots, snapshot_inventory

__all__ = ["parse_dslr_snapshots", "prune_dslr_snapshots", "stale_dslr_snapshots"]


def stale_dslr_snapshots(
    *,
    keep: int = 1,
    snapshot_tool: str = "dslr",
    in_use_tenants: set[str] | None = None,
) -> list[str]:
    """The snapshot names :func:`prune_dslr_snapshots` would delete — selection only.

    Split out so ``clean-all --dry-run`` can preview this pass with the same
    selection a live run uses, rather than describing it from the outside
    """
    dslr_cmd = find_dslr_cmd(snapshot_tool)
    if not dslr_cmd:
        return []
    in_use = in_use_tenants or set()
    return [
        old for tenant, names in snapshot_inventory(dslr_cmd).items() if tenant not in in_use for old in names[keep:]
    ]


def prune_dslr_snapshots(
    *,
    keep: int = 1,
    snapshot_tool: str = "dslr",
    in_use_tenants: set[str] | None = None,
) -> list[str]:
    """Delete old DSLR snapshots, keeping the *keep* newest per tenant.

    Returns the snapshots the tool confirmed deleted — a refused delete is reported on
    stderr and left out, so the caller never records a snapshot that is still there.

    *in_use_tenants*: tenants whose snapshots
    must NOT be touched because an in-flight worktree depends on them.
    A worktree mid-provision (state CREATED, DB not yet imported) needs
    the snapshot to remain restorable until provisioning completes;
    pruning unconditionally and globally destroys that with no way to
    recover short of a fresh remote dump. Pass the set of tenant strings
    (matching the DSLR snapshot suffix after the date) to skip entirely.
    """
    dslr_cmd = find_dslr_cmd(snapshot_tool)
    if not dslr_cmd:
        return []
    stale = stale_dslr_snapshots(keep=keep, snapshot_tool=snapshot_tool, in_use_tenants=in_use_tenants)
    deleted: list[str] = []
    for old in stale:
        sys.stdout.write(f"  Pruning DSLR snapshot: {old}\n")
        result = run.run_allowed_to_fail([*dslr_cmd, "delete", old], expected_codes=None)
        if result.returncode != 0:
            sys.stderr.write(f"  Failed to prune DSLR snapshot {old}: {result.stderr.strip()}\n")
            continue
        deleted.append(old)
    return deleted
