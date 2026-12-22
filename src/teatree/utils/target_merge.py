"""The target branch merged into a ticket's checkout: a merge, never a rebase, a force or a push.

Both callers come here: a run that is about to work on its branch, and a red merge request's update. A conflict is
aborted so the checkout stays as it was; its hunks go to whoever resolves them.
"""

from dataclasses import dataclass
from typing import Final

from teatree.utils import git
from teatree.utils.git_containment import gated_write
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import git_env_non_interactive

HUNK_LIMIT: Final = 6000
FETCH_SECONDS: Final = 120.0


@dataclass(frozen=True, slots=True)
class BranchUpdate:
    """The tip holding the target once merged in, or the hunks that stopped the merge; empty when nothing ran."""

    head: str = ""
    conflict: str = ""


def fetch_target(repo: str, target: str) -> bool:
    """*target* (``<remote>/<branch>``) as the remote holds it now, into the checkout's tracking ref of that name.

    Nothing is fetched while the remote's fetch address names another repository than its push address.
    """
    remote, _, branch = target.partition("/")
    forge, refs = ForgeGit(repo, remote), (f"refs/heads/{branch}", f"refs/remotes/{remote}/{branch}")
    if forge.split_addresses():
        return False
    # A concurrent fetch of the same ref (the CLI racing the worker) fails one side with "cannot lock ref".
    return any(
        forge.fetch_here(*refs, env=git_env_non_interactive(), timeout=FETCH_SECONDS).returncode == 0 for _ in range(2)
    )


def merge_fetched_target(repo: str, target: str) -> BranchUpdate:
    """Merge the already fetched *target* into the checkout's branch; on a conflict, abort and return the hunks."""
    if gated_write.merge(repo, ["--no-edit", target]).returncode == 0:
        return BranchUpdate(head=git.head_sha(repo=repo))
    rows = git.run(repo=repo, args=["ls-files", "--unmerged"]).splitlines()
    unmerged = sorted({row.split("\t", 1)[1] for row in rows})
    hunks = git.run(repo=repo, args=["diff", "HEAD", "--", *unmerged])[:HUNK_LIMIT] if unmerged else ""
    git.check(repo=repo, args=["merge", "--abort"])
    return BranchUpdate(conflict=hunks or f"the merge of {target} stopped before it named a conflict")
