"""Checkouts a live agent holds, and registered paths whose checkout holds other runs."""

import typer


def check_registered_paths_hold_one_checkout() -> bool:
    """WARN on a row whose checkout or clone is a directory holding other runs; the repair verb fixes it.

    A warning, not a failure: the run-exit guard already keeps such a run from signalling the others, and the
    owner is not paged for a row the factory repairs itself.
    """
    from teatree.core.worktree.container_path_repair import plan_container_path_repairs

    repairs = plan_container_path_repairs()
    for repair in repairs:
        typer.echo(
            f"WARN  Registered worktree {repair.worktree_pk} (ticket {repair.ticket_id}) records a path that holds "
            f"other runs: {repair.reason}. A run on it works there and its exit stops every process under it. "
            "Fix: t3 <overlay> worktree repair-container-paths --apply (keeps the row and its branch)."
        )
    return True


def check_occupied_checkouts() -> bool:
    """Report every checkout a live agent holds — informational, never a failure.

    An occupied checkout is the system working as designed, so this is INFO: it
    exists so a second actor wondering why its request was refused can see WHO
    holds the tree without reading the DB, and so a claim outliving its holder is
    visible rather than only discoverable at the next refusal.
    """
    from teatree.core.worktree.occupancy import held_worktrees

    for worktree, holder in held_worktrees():
        typer.echo(
            f"INFO  Checkout {worktree.worktree_path or '<unprovisioned>'} is held by {holder.describe()}. "
            "A second agent is refused it rather than sharing it. Release with "
            f"t3 <overlay> worktree release-occupancy {worktree.worktree_path} once the holder is gone."
        )
    return True
