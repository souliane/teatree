"""Whether a branch's new merge request may open, and with which checked text; the API and the push both read it."""

from collections.abc import Callable
from dataclasses import dataclass

from teatree.config.repos_row import RemoteRepository, RepoAction
from teatree.core.forge_pr_probe import PrProbe, probe_open_pr
from teatree.core.forge_push_verdict import ci_definition_pending
from teatree.core.gates.guard_rail_ratchet_gate import evaluate_guard_rail_ratchet
from teatree.core.gates.pr_creation_refusal import pr_publication_refusal
from teatree.core.intake.repo_scope import RepoIdentity
from teatree.core.push.opening_wait import opening_wait
from teatree.core.push.pr_withheld import (
    CI_DEFINITION_PR_SKIP,
    EMPTY_DELTA_PR_SKIP,
    GUARD_RAIL_SHRINK_PR_REFUSAL,
    HELD_MERGE_REQUEST,
    HELD_PR_SKIP,
    OPEN_REQUEST_UNREAD_PR_SKIP,
    PR_TEXT_PR_REFUSAL,
    empty_delta_reason,
    open_request_unread_reason,
)
from teatree.core.review.mr_text import MrText, TextRequest, hook_text
from teatree.core.worktree.branch_landed import pr_from_branch_would_be_empty
from teatree.core.worktree.branch_owner import BranchOwnership
from teatree.utils import git
from teatree.utils.git_default_branch import default_branch_or_empty

_NO_TEXT = MrText("", "")


@dataclass(frozen=True, slots=True, kw_only=True)
class NewMergeRequest:
    target: str
    text: MrText = _NO_TEXT
    open_url: str = ""
    #: The ``pr_action`` status and the reason the merge request does not open; ``None`` when it may.
    withheld: tuple[str, str] | None = None

    @property
    def opens(self) -> bool:
        return not self.open_url and self.withheld is None


def new_merge_request(
    repo: str,
    branch: str,
    *,
    open_request: Callable[[], PrProbe] | None = None,
    pushed_to: RemoteRepository | None = None,
) -> NewMergeRequest:
    """The merge request *branch* of checkout *repo* opens; *pushed_to* is the judged push's repository when known."""
    target = default_branch_or_empty(repo)
    probe = open_request() if open_request is not None else probe_open_pr(repo, branch)
    if probe.is_found:
        return NewMergeRequest(target=target, open_url=probe.url)
    if probe.is_unknown:
        return NewMergeRequest(
            target=target, withheld=(OPEN_REQUEST_UNREAD_PR_SKIP, open_request_unread_reason(branch))
        )
    remote = git.remote_url(repo=repo)
    ownership = BranchOwnership.resolve(branch, repository=RepoIdentity.from_remote(remote))
    if withheld := _withheld(repo, branch, f"origin/{target}", ownership):
        return NewMergeRequest(target=target, withheld=withheld)
    if (repository := pushed_to or RemoteRepository.from_url(remote)) is not None and (
        refusal := RepoAction.OPEN_MR.write_refusal(repository.project, forge=repository.forge)
    ):
        return NewMergeRequest(target=target, withheld=(PR_TEXT_PR_REFUSAL, refusal))
    text = hook_text(TextRequest.of(repo, branch, ownership.ticket, opening=True))
    if refusal := pr_publication_refusal(title=text.title, description=text.description, remote=remote):
        return NewMergeRequest(target=target, text=text, withheld=(PR_TEXT_PR_REFUSAL, refusal))
    return NewMergeRequest(target=target, text=text)


def _withheld(repo: str, branch: str, target: str, ownership: BranchOwnership) -> tuple[str, str] | None:
    if pr_from_branch_would_be_empty(repo, branch, target):
        return EMPTY_DELTA_PR_SKIP, empty_delta_reason(branch, target)
    if pending := ci_definition_pending(repo, branch):
        return CI_DEFINITION_PR_SKIP, pending
    if (shrunk := evaluate_guard_rail_ratchet(repo)) is not None:
        return GUARD_RAIL_SHRINK_PR_REFUSAL, shrunk
    if wait := opening_wait(ownership):
        return HELD_PR_SKIP, f"{HELD_MERGE_REQUEST}{wait}"
    return None
