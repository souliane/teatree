from functools import partial
from pathlib import Path

from django.db import DatabaseError, transaction

from teatree.config.branch_namespace import branch_prefix
from teatree.config.repos_row import DeclaredReposError
from teatree.core import forge_push
from teatree.core.backend_registry import get_backend_provider
from teatree.core.management.commands._ensure_pr import defer_unpushed_pr, settle_published_pr
from teatree.core.management.commands._ensure_pr_destination import PrPublication
from teatree.core.management.commands._ensure_pr_result import EnsurePrResult
from teatree.core.management.commands._review_publication_preconditions import (
    ReviewPublicationError,
    factory_project,
    review_destination,
    review_task,
    review_worktree_path,
    review_writer,
)
from teatree.core.models import PendingPullRequest, Task, Ticket
from teatree.core.provision.followup_adopt import adopt_branch_ticket
from teatree.core.provision.worktree_adopt import WorktreeAdoptError, path_owner_for
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils.env import scoped_environ
from teatree.utils.forge import PUSH_TOKEN_ENV
from teatree.utils.git_containment.mirror import MirrorRefusalError
from teatree.utils.git_forge import ForgeAddress, ForgeGit
from teatree.utils.git_upstream import branch_upstream
from teatree.utils.run import CommandFailedError


def _record_checkout(task: Task, forge: ForgeGit, branch: str, project: str) -> Ticket:
    if branch_upstream(forge.checkout, branch).effective_remote != "origin":
        msg = "The review branch must use origin as its upstream remote."
        raise ReviewPublicationError(msg)
    ticket = adopt_branch_ticket(
        Path(forge.checkout), branch, repo_name=project, overlay_name=task.ticket.overlay, forge=forge
    )
    agent_id = task.session.recording_identity()
    ticket.ensure_session(agent_id=agent_id).visit_phase("coding", agent_id=agent_id)
    return ticket


def _expect_pushed_commit(repo: str, branch: str, address: ForgeAddress, sha: str) -> None:
    updated = PendingPullRequest.objects.filter(repo_path=repo, branch=branch, review_destination=address.url).update(
        review_sha=sha
    )
    if not updated:
        msg = "The review publication obligation was retired before the push."
        raise ReviewPublicationError(msg)


def _retry_publication(owed: PendingPullRequest, path: Path) -> PrPublication:
    address = ForgeAddress.from_url(owed.review_destination)
    if address.name.casefold() != factory_project():
        msg = "The owed review destination no longer names the factory repository."
        raise ReviewPublicationError(msg)
    row = path_owner_for(path)
    if row is None or row.branch != owed.branch or row.repo_path.casefold() != address.project.casefold():
        msg = "The review checkout no longer records the branch's ticket."
        raise ReviewPublicationError(msg)
    credential = review_writer(address)
    host = get_backend_provider().build_github_host(token=credential.token)
    return PrPublication(str(path), owed.branch, address, owed.review_sha, row.ticket, host, credential)


def settle_review_obligation(repo: str, branch: str, *, sent: PrPublication | None = None) -> EnsurePrResult | None:
    path = Path(repo).resolve()
    bound = PendingPullRequest.objects.filter(repo_path=str(path), branch=branch).exclude(review_destination="")
    if sent is None and not bound.exists():
        return None
    with transaction.atomic():
        owed = bound.select_for_update().first()
        if owed is None:
            return None if sent is None else settle_published_pr(sent, existing_only=True)
        return _settle_locked_review(owed, path, sent)


def _settle_locked_review(owed: PendingPullRequest, path: Path, sent: PrPublication | None) -> EnsurePrResult:
    branch = owed.branch
    if not owed.review_sha:
        return EnsurePrResult(branch=branch, error="No judged commit has been sent for review publication.")
    if sent is not None and (sent.address.url, sent.sha) != (owed.review_destination, owed.review_sha):
        return EnsurePrResult(branch=branch, error="A different review publication is now owed for this checkout.")
    result = settle_published_pr(sent if sent is not None else _retry_publication(owed, path))
    if result.get("url") and not result.get("error"):
        owed.delete()
    return result


def _publish_review(task: Task, path: Path, branch: str, address: ForgeAddress) -> EnsurePrResult:
    repo = str(path)
    credential = review_writer(address)
    forge = ForgeGit(repo, push_to=address)
    write_env = credential.git_env("github")
    scope = forge_push.PushPublication(address, credential, partial(_expect_pushed_commit, repo, branch, address))
    with scoped_environ(write_env, remove=PUSH_TOKEN_ENV.values()):
        ticket = _record_checkout(task, forge, branch, address.project.casefold())
    pending = defer_unpushed_pr(repo, branch, review_destination=address.url, owning_ticket=ticket)
    if pending.get("error") or not pending.get("owed"):
        return pending
    with scoped_environ(write_env, remove=PUSH_TOKEN_ENV.values()):
        pushed = forge_push.push_branch(repo=repo, branch=branch, ship_opens_pr=True, publication=scope)
    if not pushed.ok:
        return EnsurePrResult(branch=branch, error=pushed.detail)
    host = get_backend_provider().build_github_host(token=credential.token)
    sent = PrPublication(repo, branch, address, pushed.pushed_sha, ticket, host, credential)
    return settle_review_obligation(repo, branch, sent=sent) or EnsurePrResult(
        branch=branch, error="The review publication obligation could not be found."
    )


def publish_architectural_review(*, branch_name: bool) -> str | EnsurePrResult:
    branch = ""
    try:
        task = review_task()
        branch = f"{branch_prefix()}review-{task.pk}"
        if branch_name:
            return branch
        path = review_worktree_path(branch)
        result = _publish_review(task, path, branch, review_destination(path))
    except (
        CommandFailedError,
        DatabaseError,
        DeclaredReposError,
        MirrorRefusalError,
        OutboundBlockedError,
        ReviewPublicationError,
        WorktreeAdoptError,
    ) as exc:
        return EnsurePrResult(branch=branch, error=str(exc))
    if not result.get("url") and not result.get("error"):
        result["error"] = result.get("skipped") or "The review pull request could not be verified."
    return result
