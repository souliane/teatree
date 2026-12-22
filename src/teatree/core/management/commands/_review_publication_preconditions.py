"""What an architectural review publication requires before it pushes.

Its active run, the linked worktree, the factory repository and a writer for it.
"""

from pathlib import Path

from teatree.config.repos_row import readable_declared_row
from teatree.core import forge_push
from teatree.core.forge_push_verdict import ForgeCredential
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.invocation_cwd import operator_cwd
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE
from teatree.core.models import Task
from teatree.core.push.remote_urls import RemoteUrls
from teatree.utils import git
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.git_forge import ForgeAddress
from teatree.utils.git_worktree_query import canonical_repo_root, worktree_for_branch


class ReviewPublicationError(RuntimeError):
    pass


def review_task() -> Task:
    task = Task.objects.task_of_this_run()
    if (
        task is None
        or task.phase != ARCHITECTURAL_REVIEW_PHASE
        or task.status not in Task.Status.active()
        or task.ticket.issue_url != LoopAnchorScheme.ARCHITECTURAL_REVIEW.url(task.ticket.overlay)
    ):
        msg = "Review publication requires an active architectural review run."
        raise ReviewPublicationError(msg)
    return task


def review_worktree_path(branch: str) -> Path:
    path = operator_cwd().resolve()
    clone = canonical_repo_root(path)
    row = worktree_for_branch(str(clone), branch) if clone is not None and clone != path else None
    if row is None or row.path.resolve() != path or git.current_branch(repo=str(path)) != branch:
        msg = f"Run this command from the linked worktree for this review's branch {branch!r}."
        raise ReviewPublicationError(msg)
    return path


def factory_project() -> str:
    factory = readable_declared_row().factory_repo_row
    if factory is None:
        msg = "No factory repository is declared."
        raise ReviewPublicationError(msg)
    return f"{FORGE_HOSTS['github']}/{factory.canonical_path}"


def review_destination(path: Path) -> ForgeAddress:
    expected = factory_project()
    urls = RemoteUrls.read(repo=str(path), remote="origin")
    fetch, push = ForgeAddress.from_url(urls.fetch), ForgeAddress.from_url(urls.push)
    if fetch.name.casefold() != expected or push.name.casefold() != expected:
        msg = "Review publication uses the declared GitHub factory repository for both fetch and push."
        raise ReviewPublicationError(msg)
    return push


def review_writer(destination: ForgeAddress) -> ForgeCredential:
    credential = forge_push.resolve_forge_credential(forge="github", address=destination)
    if not credential.is_available:
        msg = f"github_token_pass_key for the factory repository is {credential.state.value}: {credential.detail}"
        raise ReviewPublicationError(msg)
    return credential
