"""The one product-merge rule: an approval the forge accepts at the head, or the owner's order (never on Renovate's)."""

from collections.abc import Iterable
from dataclasses import dataclass

from teatree.approvals.head_review import review_at, reviewer_at
from teatree.backends.gitlab.approval_at_head import Approvals, UndatedApprovalError
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.owner_order import owner_order
from teatree.core.review.forge_actors import is_renovate_mr
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, approvals_for_head, notes, username
from teatree.forge_identity.users import ConfiguredOperators
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError
from teatree.personal_actions import merges_as_the_owner
from teatree.types import RawAPIDict


def _folded(logins: Iterable[object]) -> frozenset[str]:
    return frozenset(login.strip().casefold() for login in logins if isinstance(login, str) and login.strip())


@dataclass(frozen=True, slots=True)
class ApprovalRule:
    """What lets one merge request merge besides an approval: whether it is Renovate's, and the order standing in."""

    renovate: bool
    order: OwnerGrant | None


def order_stands_in(url: str, detail: RawAPIDict) -> OwnerGrant | None:
    """The owner's order in a colleague's place, except on Renovate's: there the factory's own review stands in."""
    return None if is_renovate_mr(detail) else owner_order(url)


def approval_rule(url: str, detail: RawAPIDict) -> ApprovalRule:
    return ApprovalRule(is_renovate_mr(detail), order_stands_in(url, detail))


def independent_approvers_at(merge_request: GitLabMergeRequest, head: str) -> frozenset[str]:
    """Who GitLab lists as approving *head* itself, bar the author, a bot account and the factory's token accounts.

    GitLab decides who may approve: the full approval records at the current head are read
    (:meth:`~teatree.backends.gitlab.approval_at_head.Approvals.independent_since`), and no registry row is needed.
    """
    return _independent(merge_request, head, approvals_for_head(merge_request, head))


def _independent(
    merge_request: GitLabMergeRequest, head: str, approvals: RawAPIDict, *, ours: frozenset[str] | None = None
) -> frozenset[str]:
    author = username(merge_request.detail().get("author"))
    recorded = Approvals(approvals, notes(merge_request.discussions()), author=author)
    counted = recorded.independent_since(
        merge_request.head_pushed_at(head),
        factory_logins=(),
        excluded_logins=(ours or frozenset()) | _folded(declared_identities_for_url(merge_request.url)),
        require_dates=ours is not None,
    )
    return independent_of(counted, author=author, url=merge_request.url)


def independent_of(approvers: Iterable[str], *, author: str, url: str) -> frozenset[str]:
    """The approvers that count on either forge, bar the author and the accounts the factory's token signs in as.

    The forge read already left out a bot account; on GitHub it also keeps only an account with write access to the
    repository, and on GitLab the project's approval rules decide who may approve.
    """
    return _folded(approvers) - _folded((author, *declared_identities_for_url(url)))


def counted_approvers_at(merge_request: GitLabMergeRequest | GitHubPullRequest, head: str) -> frozenset[str]:
    """The approvers of *head* that let a product merge request merge, once the forge's approval rules are met there.

    Never the owner, the merge account or an account the factory's token signs in as (with the author and any bot
    account, by :func:`independent_of`), and nobody while the owner cannot be named.
    """
    github = isinstance(merge_request, GitHubPullRequest)
    if not (owner := owner_login("github" if github else "gitlab")):
        return frozenset()
    ours = _folded((owner, ConfiguredOperators.resolve()))
    if github:
        return _github_approvers_at(merge_request, head, ours=ours)
    approvals = approvals_for_head(merge_request, head)
    if approvals.get("approvals_left") != 0:
        return frozenset()
    return _independent(merge_request, head, approvals, ours=ours) - ours


def _github_approvers_at(pull: GitHubPullRequest, head: str, *, ours: frozenset[str]) -> frozenset[str]:
    """A writer's approval of *head* counts once GitHub decides the reviews are in, or they reach the required count."""
    counted = independent_of(pull.approvers_at(head), author=username(pull.detail().get("author")), url=pull.url) - ours
    if pull.forge_review_decision() != "APPROVED" and len(counted) < pull.required_reviews():
        return frozenset()
    return counted


def colleague_approver_at(merge_request: GitLabMergeRequest | GitHubPullRequest, head: str) -> str:
    """The first counted approver of *head*, else ``""``."""
    return min(counted_approvers_at(merge_request, head), default="")


def owner_login(forge: str = "gitlab") -> str:
    """The *forge* login of the registry's single admin (or its merge pool's holder), ``""`` when it names none."""
    try:
        handle = Operator.objects.named_admin().gitlab_handle
    except OperatorRoleError:
        return ""
    return handle if forge == "gitlab" else ConfiguredOperators.forge_login(handle, forge)


def clearing_reviewer_at(merge_request: GitLabMergeRequest, head: str) -> str:
    """Whom *head* is cleared for once approval rules are met: a counted approver, else the ordered reviewer.

    A Renovate merge request is cleared for the reviewer alone, once ``renovate_refusal`` is empty, except on an
    instance that merges as its owner, where a colleague's approval clears it as it clears the owner's own.
    """
    detail = merge_request.detail()
    if is_renovate_mr(detail) and not merges_as_the_owner():
        return "" if renovate_refusal(merge_request, head) else reviewer_at(merge_request, head)
    try:
        if approver := colleague_approver_at(merge_request, head):
            return approver
    except UndatedApprovalError:
        if ordered := _ordered_reviewer_at(merge_request, head, detail):
            return ordered
        raise
    return _ordered_reviewer_at(merge_request, head, detail)


def _ordered_reviewer_at(merge_request: GitLabMergeRequest, head: str, detail: RawAPIDict) -> str:
    if (
        not order_stands_in(merge_request.url, detail)
        or approvals_for_head(merge_request, head).get("approvals_left") != 0
    ):
        return ""
    return reviewer_at(merge_request, head)


def renovate_refusal(merge_request: GitLabMergeRequest, head: str) -> str:
    """Why a Renovate merge request is not cleared at *head*, else ``""``: its clean review, then GitLab's own rules."""
    if review_at(merge_request, head) is None:
        return f"no clean factory review of this Renovate merge request at {head[:8]}"
    left = approvals_for_head(merge_request, head).get("approvals_left")
    return "" if left == 0 else f"the approval rules still require {left} approval(s) at {head[:8]}"
