"""Pre-merge migration-fork pre-flight for the ``ticket clear`` command.

The command-layer sibling of :mod:`_clear_branch_currency`: on the CLEAR's
checkout it runs
:func:`teatree.core.migration_leaf_probe.sha_forks_migration_graph`
BEFORE :meth:`MergeClear.issue`. A forked migration graph (two branches
each adding a migration off the same parent) reaches ``clear+merge`` with
CI green, then breaks the post-merge self-DB ``migrate`` with
``Conflicting migrations detected``; this catches it at CLEAR time so the
gate never certifies a state that is not end-to-end mergeable.

Without a resolvable checkout the check is skipped (:func:`clear_local_refusal`): "if we can verify, refuse;
if we can't, don't block".
"""

from teatree.core.migration_leaf_probe import sha_forks_migration_graph
from teatree.core.models import Ticket
from teatree.core.worktree.target_branch import resolve_target_branch

MIGRATION_LEAF_CONFLICT_REASON = "migration_leaf_conflict"


def check_clear_migration_fork(reviewed_sha: str, ticket: Ticket, repo: str) -> str | None:
    """Refuse a CLEAR when ``reviewed_sha`` merged onto target forks the migration graph of the checkout *repo*.

    Returns an actionable error string naming the conflicting migration leaves
    on a real fork, or ``None`` to proceed (a linear graph).
    """
    target = resolve_target_branch(ticket, repo)
    conflict = sha_forks_migration_graph(repo, reviewed_sha, target)
    if conflict is None:
        return None
    leaves = ", ".join(conflict.leaf_names)
    return (
        f"[{MIGRATION_LEAF_CONFLICT_REASON}] merging {reviewed_sha[:8]} onto {target} would fork "
        f"the {conflict.app_label!r} migration graph: {conflict.leaf_count} leaf nodes ({leaves}). "
        f"Two migrations branch off the same parent — the post-merge `migrate` would fail with "
        f"'Conflicting migrations detected'. Merge {target} into the branch, run "
        f"`python manage.py makemigrations --merge` to reconcile the leaves, and re-attest the "
        f"post-merge SHA before issuing a CLEAR."
    )
