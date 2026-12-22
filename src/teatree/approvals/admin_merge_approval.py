"""A merge into the factory's own repos needs only GitLab's own rules; any other a colleague's approval or an order.

An instance whose action list names no solo merge holds every repo to one rule: the owner's own merge request,
approved at its head by someone GitLab's approvals list who is neither the owner, the author nor a bot, with green
checks, no open thread, outside the repositories and requests left to another team, and not held off by the owner. An
admin's order given for the head it merges stands in for the approval and needs the repository's ``merge`` action
alone; every other merge needs ``merge_unattended``. An instance that lists no own_mr_merge merges nothing.
"""

import httpx

from teatree.approvals.attended_merge import ordered_at_head
from teatree.approvals.colleague_approval import (
    approval_rule,
    colleague_approver_at,
    independent_approvers_at,
    independent_of,
    order_stands_in,
    owner_login,
    renovate_refusal,
)
from teatree.approvals.devops_owned import merge_exclusion
from teatree.approvals.personal_merge_read import PERSONAL_READS, gitlab_read
from teatree.backends.gitlab.forge_users import is_bot_account
from teatree.config.closed_projects import refuses_write
from teatree.config.repos_row import RepoAction, allows
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergeAwaitingError, MergePreconditionError
from teatree.core.models.ticket_start_record import StartHold
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError, username
from teatree.merge_gates import merge_ask
from teatree.operators.operator_handle import canonical_handle
from teatree.personal_actions import RiskyAction, can_act, merges_as_the_owner
from teatree.types import RawAPIDict
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef

_UNREADABLE = (MergeRequestUnreadableError, httpx.HTTPError, ValueError)


class MergeAwaitingApprovalError(MergeAwaitingError):
    pass


def admin_approval_at_head(slug: str, pr_id: int, head: str, *, forge: str = "gitlab") -> str:
    """Who approved the merge at *head*: ``slack:<id>`` from a merge card, else ``<forge>:<login>`` there, or ``""``.

    On the forge it is anyone the forge accepts as approving *head* itself who is neither the author nor an account the
    factory's own token signs in as; no registry row is read.
    """
    on_forge = _admin_github_approval if forge == "github" else _admin_gitlab_approval
    return merge_ask.admin_answer_at(slug, pr_id, head) or on_forge(slug, pr_id, head)


def assert_approved(ref: PrRef, head: str) -> None:
    if not can_act(RiskyAction.OWN_MR_MERGE):
        msg = f"{ref.slug}!{ref.pr_id} is not merged: this instance lists no {RiskyAction.OWN_MR_MERGE}"
        raise MergePreconditionError(msg)
    if refuses_write(ref.slug):
        msg = f"{ref.slug}!{ref.pr_id} is not merged: {ref.slug} is closed to the factory's writes"
        raise MergePreconditionError(msg)
    if merges_as_the_owner():
        _assert_personal_merge_rule(ref, head)
        return
    if allows(ref.slug, RepoAction.WRITE_AS_BOT, forge=ref.host_kind):
        return
    if reason := _colleague_refusal(_merge_request_url(ref.slug, ref.pr_id), head):
        msg = f"{ref.slug}!{ref.pr_id} is not merged at {head[:8]}: {reason}"
        raise MergeAwaitingApprovalError(msg)


def _assert_personal_merge_rule(ref: PrRef, head: str) -> None:
    url = _merge_request_url(ref.slug, ref.pr_id, forge=ref.host_kind)
    target = f"{ref.slug}!{ref.pr_id}"
    if StartHold.covers(url):
        msg = f"{target} is not merged here: the owner keeps the factory off it"
        raise MergePreconditionError(msg)
    try:
        read = PERSONAL_READS.get(ref.host_kind, gitlab_read)(url, head)
        detail, threads = read.detail, read.threads
        ordered = order_stands_in(url, detail) is not None
        attended = ordered and ordered_at_head(url, read.request, head)
        owner = "" if ordered else owner_login(ref.host_kind)
        colleague = ordered or colleague_approver_at(read.request, head)
    except _UNREADABLE as unread:
        msg = f"{target} could not be read, so the rule of a personal instance cannot be judged"
        raise MergePreconditionError(msg) from unread
    needed = RepoAction.MERGE if attended else RepoAction.MERGE_UNATTENDED
    if reason := merge_exclusion(ref.slug, detail, forge=ref.host_kind, action=needed):
        unordered = f"no admin ordered it at {head[:8]}, and " if ordered and not attended else ""
        msg = f"{target} is not merged here: {unordered}{reason}"
        raise MergePreconditionError(msg)
    if not ordered and (reason := _not_the_owners(detail, owner, url=url, forge=ref.host_kind)):
        msg = f"{target} is not merged here: {reason}"
        raise MergePreconditionError(msg)
    if threads:
        msg = f"{target} is not merged yet: a review thread is unresolved"
        raise MergeAwaitingApprovalError(msg)
    if read.changes_requested:
        msg = f"{target} is not merged yet: a reviewer asked for changes"
        raise MergeAwaitingApprovalError(msg)
    if (checks := CodeHostQuery.for_ref(ref).required_checks_status()) != "green":
        msg = f"{target} is not merged yet: the required checks are {checks}, not green"
        raise MergeAwaitingApprovalError(msg)
    if not colleague:
        msg = f"{target} is not merged at {head[:8]}: no colleague approved it at {head[:8]}"
        raise MergeAwaitingApprovalError(msg)


def _not_the_owners(detail: RawAPIDict, owner: str, *, url: str, forge: str) -> str:
    """Merged as the owner: their own, a GitLab bot's (a pin or release stays theirs) or a declared GitHub login's.

    On GitHub a login that only looks like a bot's is nobody's: it needs their recorded order.
    """
    if not owner:
        return "the owner cannot be named: the operator registry names no single admin"
    author = canonical_handle(username(detail.get("author")))
    if author == canonical_handle(owner):
        return ""
    if forge == "github":
        ours = author in {canonical_handle(login) for login in declared_identities_for_url(url)}
    else:
        ours = is_bot_account(detail.get("author"))
    return "" if ours else "its author is not the owner"


def _merge_request_url(slug: str, pr_id: int, *, forge: str = "gitlab") -> str:
    return pull_request_url(forge, slug, pr_id)


def _is_head(detail: RawAPIDict, head: str) -> bool:
    return str(detail.get("sha") or "").lower() == head.lower()


def _at_head(url: str, head: str) -> tuple[GitLabMergeRequest, RawAPIDict] | None:
    merge_request = GitLabMergeRequest.for_url(url)
    detail = merge_request.detail()
    return (merge_request, detail) if _is_head(detail, head) else None


def _admin_gitlab_approval(slug: str, pr_id: int, head: str) -> str:
    try:
        if (live := _at_head(_merge_request_url(slug, pr_id), head)) is None:
            return ""
        approved = independent_approvers_at(live[0], head)
    except _UNREADABLE:
        return ""
    return f"gitlab:{min(approved)}" if approved else ""


def _admin_github_approval(slug: str, pr_id: int, head: str) -> str:
    url = pull_request_url("github", slug, pr_id)
    try:
        pull = GitHubPullRequest.for_url(url)
        detail = pull.detail()
        approvers = pull.approvers_at(head) if _is_head(detail, head) else set()
    except _UNREADABLE:
        return ""
    approved = independent_of(approvers, author=username(detail.get("author")), url=url)
    return f"github:{min(approved)}" if approved else ""


def _colleague_refusal(url: str, head: str) -> str:
    try:
        merge_request = GitLabMergeRequest.for_url(url)
        detail = merge_request.detail()
        rule = approval_rule(url, detail)
        at_head = _is_head(detail, head)
        if rule.renovate:
            return renovate_refusal(merge_request, head) if at_head else f"it no longer holds {head[:8]}"
        approver = colleague_approver_at(merge_request, head) if at_head else ""
    except _UNREADABLE:
        return f"the merge request could not be read, so no approval at {head[:8]} can be told"
    if rule.order or approver:
        return ""
    return f"no colleague approved it at {head[:8]}"
