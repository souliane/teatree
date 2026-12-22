"""Whether a person stands behind one merge: an admin ordered it once the head it merges was on the request."""

from datetime import datetime

from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.owner_grant_source import LISTENER_PREFIX
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE
from teatree.ops.models import Operator


def ordered_at_head(url: str, request: GitHubPullRequest | GitLabMergeRequest, head: str) -> bool:
    """Whether an admin ordered the merge of exactly *url* after *head* was last pushed; an unread push has no order."""
    said = [order.said_at for order in OwnerGrant.objects.all_naming(PRODUCT_APPROVAL_GATE, url) if _by_an_admin(order)]
    if not said:
        return False
    pushed = _pushed_at(request, head)
    return pushed is not None and max(said) >= pushed


def _by_an_admin(order: OwnerGrant) -> bool:
    """A chat order is recorded under its sender's chat id, a dashboard order under the signed-in person's key."""
    if order.recorded_by.startswith(LISTENER_PREFIX):
        return Operator.objects.admin_with_slack_id(order.recorded_by.removeprefix(LISTENER_PREFIX)) is not None
    return OperatorIdentity.objects.may_authorize(order.recorded_by)


def _pushed_at(request: GitHubPullRequest | GitLabMergeRequest, head: str) -> datetime | None:
    try:
        return request.head_pushed_at(head)
    except MergeRequestUnreadableError:
        return None
