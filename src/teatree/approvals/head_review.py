"""The factory's clean review of a merge request at a head, and who gave it."""

from teatree.approvals.authorizing_verdict import authorizing_verdict_at
from teatree.core.models import ReviewVerdict
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest


def review_at(merge_request: GitLabMergeRequest, head: str) -> ReviewVerdict | None:
    return authorizing_verdict_at(slug=merge_request.slug, pr_id=merge_request.iid, head_sha=head)


def reviewer_at(merge_request: GitLabMergeRequest, head: str) -> str:
    # The clearance records its reviewer as having reviewed the head, so it names who did and never the owner.
    review = review_at(merge_request, head)
    return review.reviewer_identity if review else ""
