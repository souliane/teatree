from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.sha_bind import read_at_live_head
from teatree.core.modelkit.diff_scope import ChangedFileSet
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models.review_checkout import review_checkout, review_pull_requests
from teatree.core.models.review_target import ReviewTarget, review_target_for_task, review_target_for_ticket
from teatree.utils import git
from teatree.utils.git_remote import host_from_remote
from teatree.utils.git_replay import asked
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket


class ReviewScopeError(RuntimeError):
    """The changed paths that decide which review skills a dispatch loads cannot be read."""


@dataclass(frozen=True, slots=True)
class ReviewSkillDiff:
    repository: str
    head_sha: str
    paths: frozenset[str]

    @classmethod
    def read(cls, ticket: "Ticket", task: "Task | None" = None) -> "ReviewSkillDiff":
        target = review_target_for_task(task) if task else review_target_for_ticket(ticket, include_recorded_pr=True)
        if target is not None:
            return asked(f"review-skill-diff:{target.pr_url}:{target.slug}:{target.pr_id}", lambda: _pull_diff(target))
        if review_pull_requests(ticket, task):
            msg = "Could not read review scope: the ticket has no single identifiable live pull request."
            raise ReviewScopeError(msg)
        return _checkout_diff(ticket, task)


def _checked_diff(repository: str, head: str, paths: list[str]) -> ReviewSkillDiff:
    if not paths:
        msg = f"The review target in {repository} has no changed paths at head {head}."
        raise ReviewScopeError(msg)
    changed = ChangedFileSet.known(paths)
    if not changed.available:
        msg = f"Could not read the changed paths in {repository} at head {head}."
        raise ReviewScopeError(msg)
    return ReviewSkillDiff(repository, head.lower(), frozenset(changed.paths))


def _pull_diff(target: ReviewTarget) -> ReviewSkillDiff:
    url_ref = pr_ref_from_url(target.pr_url)
    ref = PrRef(target.slug, target.pr_id, target.host_kind, url_ref.host if url_ref is not None else "")
    if url_ref is not None and not ref.same_pr(url_ref):
        msg = "Could not read the pull request diff because the recorded target and its URL disagree."
        raise ReviewScopeError(msg)
    repository = "/".join(filter(None, (ref.host, ref.slug))).casefold()
    try:
        query = CodeHostQuery.for_ref(ref)
        head, paths = read_at_live_head(query.live_head_sha, query.pr_changed_paths)
    except EvidenceUnavailableError as exc:
        msg = f"Could not read the pull request diff at a stable head in {repository}."
        raise ReviewScopeError(msg) from exc
    except Exception as exc:
        msg = f"Could not read the pull request diff in {repository}."
        raise ReviewScopeError(msg) from exc
    return _checked_diff(repository, head, paths)


def _checkout_diff(ticket: "Ticket", task: "Task | None") -> ReviewSkillDiff:
    checkout = review_checkout(ticket, task)
    if checkout is None:
        msg = "Could not read review scope: the ticket has no single identifiable checkout."
        raise ReviewScopeError(msg)
    path = checkout.checkout_path if checkout.claims_a_path else ""
    repository = project_repo_identity_for_ticket(ticket).canonical(checkout.repo_path)
    if not path or not repository or not git.is_git_checkout(path):
        msg = f"Could not read the review checkout in {repository or 'the target repository'}."
        raise ReviewScopeError(msg)
    try:
        head = git.head_sha(path)
        paths = git.changed_files(path, head=head)
    except (CommandFailedError, OSError) as exc:
        msg = f"Could not read the checkout diff in {repository}."
        raise ReviewScopeError(msg) from exc
    host = host_from_remote(git.remote_url(path))
    return _checked_diff("/".join(filter(None, (host, repository))).casefold(), head, paths)
