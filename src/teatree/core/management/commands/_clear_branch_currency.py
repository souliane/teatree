"""Branch-currency pre-flight for the ``ticket clear`` command.

Extracted from :mod:`teatree.core.management.commands.ticket` so the
command file stays under the module-health LOC ceiling. The check runs
BEFORE :meth:`MergeClear.issue`.

**Conflict-only (relaxed).** A CLEAR is refused only when the
reviewed SHA both trails the target branch AND the merge would produce
real conflicts an automatic squash-merge could not resolve. A branch
that is merely behind but conflict-free is allowed through: requiring a
rebase/update-branch in that case adds friction without safety, since
the forge re-applies the branch's diff onto the live target at squash-merge
time and the merge-time live-CI re-check still guards correctness.
"""

from teatree.core.models import Ticket
from teatree.core.worktree.branch_currency import sha_conflicts_with_target
from teatree.core.worktree.target_branch import resolve_target_branch


def check_clear_branch_currency(reviewed_sha: str, ticket: Ticket, repo: str) -> str | None:
    """Refuse a CLEAR only when ``reviewed_sha`` *conflicts* with target in the CLEAR's checkout *repo*.

    Returns an actionable error string on a real conflict, or ``None``
    to proceed (including the behind-but-mergeable case).
    """
    target = resolve_target_branch(ticket, repo)
    conflict = sha_conflicts_with_target(repo, reviewed_sha, target)
    if conflict is None:
        return None
    paths_str = ", ".join(conflict.conflicting_paths) if conflict.conflicting_paths else "(see git status)"
    return (
        f"reviewed_sha {reviewed_sha[:8]} conflicts with {target} in: {paths_str}. "
        f"Merge {target} into the branch, resolve the conflicts, and re-attest the "
        f"post-merge SHA before issuing a CLEAR. (Being behind alone is fine — only a "
        f"real merge conflict blocks the CLEAR.)"
    )
