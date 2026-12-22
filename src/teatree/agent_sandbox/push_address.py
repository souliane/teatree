"""Where runs write the checkouts, a checkout pushes only to the repository its worktree row names.

The push address is read from the checkout's own configuration, which a run can write; the worktree row is not. The
address is read once, compared once, and handed back to be used for every remote call of the push.
"""

from teatree.config.repos_row import RemoteRepository
from teatree.core.push.judged_push import PinnedAddress
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.deploy_roles import in_control_plane
from teatree.merge_gates.mandatory_e2e_ticket_repos import project_path_of
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from teatree.utils.gitlab_project_path import canonical_project_path


def own_project(repo_path: str) -> str:
    """The project a worktree row's ``repo_path`` names: a declared repository's, or the path itself; else ``""``."""
    return canonical_project_path(project_path_of(repo_path) or ("" if repo_path.startswith("/") else repo_path))


def _pushed_project(address: ForgeAddress) -> str:
    """The project *address* names; an address pinned without a name names the one its URL does."""
    if named := canonical_project_path(address.project):
        return named
    repository = RemoteRepository.from_url(address.url)
    return repository.project if repository is not None else ""


def worktree_address_refusal(repo: str, *, repo_path: str, address: ForgeAddress) -> str:
    if not (own := own_project(repo_path)):
        return f"the worktree of {repo} names no project ({repo_path!r}) to push to"
    pushed = _pushed_project(address)
    if pushed == own:
        return ""
    return f"the push address of {repo} names {pushed or 'no project'}, not {own}, the repository of its worktree"


def judged_address(forge: ForgeGit) -> PinnedAddress:
    """The one address a push through *forge* may go to, read once, or why none; no pin outside the control plane."""
    if not in_control_plane():
        return PinnedAddress()
    repo = forge.checkout
    try:
        address = forge.push_address()
    except MirrorRefusalError as exc:
        return PinnedAddress(refusal=f"the push address of {repo} cannot be judged: {exc}")
    # Matched by the literal, resolved and mount spellings of the path, and of the directories above it.
    if (row := match_worktree_by_path(repo)) is None:
        return PinnedAddress(refusal=f"no worktree records {repo}, so no repository is named for its push")
    if refusal := worktree_address_refusal(repo, repo_path=row.repo_path, address=address):
        return PinnedAddress(refusal=refusal)
    return PinnedAddress(address=address)
