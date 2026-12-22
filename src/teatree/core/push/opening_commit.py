"""Whether the push that alone opens a branch's merge request may open it, and the target it merges in first.

Git sends push options only with a ref update, so a branch the remote holds at its tip opens nothing until it gets a new
commit: the merge of its freshly fetched target, which the push's checks then judge like any commit.
"""

from dataclasses import dataclass

from teatree.core.backend_factory import code_host_for_repo_from_overlay
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.forge_push import ObservedRemoteRef
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.worktree.branch_currency import fetch_target_head, predict_merge_conflicts
from teatree.core.worktree.branch_landed import merge_leaves_target_unchanged
from teatree.utils import git
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import git_env_non_interactive, run_with_status

NEXT_COMMIT = (
    f"{HELD_MERGE_REQUEST}its next commit: the branch is on the remote at its tip and its target has nothing new"
)


@dataclass(frozen=True, slots=True)
class OpeningPlan:
    merge_from: str = ""
    held: str = ""


def opening_plan(repo: str, branch: str, target: str) -> OpeningPlan:
    """Hold, merge *target* in first, or push as is: the plan of the push that alone opens *branch*'s merge request."""
    if settled := _settled_request(repo, branch):
        return OpeningPlan(held=settled)
    ref = BranchRef(branch)
    remote = ObservedRemoteRef.observe(ForgeGit(repo), branch=ref, env=git_env_non_interactive())
    if not remote.reachable:
        return OpeningPlan(held=f"{HELD_MERGE_REQUEST}the remote to list {branch}")
    tip = local_tip(repo=repo, ref=ref.qualified)
    return _merge_plan(repo, branch, tip, target) if tip and tip == remote.sha else OpeningPlan()


def _merge_plan(repo: str, branch: str, tip: str, target: str) -> OpeningPlan:
    if git.current_branch(repo=repo) != branch:
        return OpeningPlan(held=f"{HELD_MERGE_REQUEST}a checkout on {branch}, where {target} can be merged in")
    fetched = f"origin/{target}"
    if not fetch_target_head(repo, fetched):
        return OpeningPlan(held=f"{HELD_MERGE_REQUEST}{target} to be fetched")
    if merge_leaves_target_unchanged(repo, tip, fetched):
        return OpeningPlan(held=f"the work of {branch} is already in {target}, so its push opens no merge request")
    if run_with_status(repo=repo, args=["merge-base", "--is-ancestor", fetched, tip]).returncode == 0:
        return OpeningPlan(held=NEXT_COMMIT)
    if (conflicts := predict_merge_conflicts(repo, tip, fetched)) != ():
        listed = ", ".join(conflicts) if conflicts else "paths that could not be read"
        return OpeningPlan(
            held=f"{HELD_MERGE_REQUEST}a person to merge {target} into {branch}: it conflicts in {listed}"
        )
    return OpeningPlan(merge_from=f"refs/remotes/{fetched}")


def _settled_request(repo: str, branch: str) -> str:
    try:
        host = code_host_for_repo_from_overlay(repo)
    except BackendResolutionError:
        host = None
    url = None if host is None else host.fetch_settled_pr_url_for_branch(repo=repo, branch=branch)
    if url is None:
        return f"{HELD_MERGE_REQUEST}the forge to say whether {branch} already had a merge request"
    if not url:
        return ""
    return f"{HELD_MERGE_REQUEST}a person: {url} of {branch} was closed or merged, so its push opens no new one"
