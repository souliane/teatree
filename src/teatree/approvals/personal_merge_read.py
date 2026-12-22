"""A merge request as the personal merge rule reads it, from GitLab or from GitHub."""

from dataclasses import dataclass

from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, unresolved_threads
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class PersonalMergeRead:
    """A merge request as the personal rule reads it: the request, its detail, open threads and change requests."""

    request: GitLabMergeRequest | GitHubPullRequest
    detail: RawAPIDict
    threads: int
    changes_requested: bool = False


def gitlab_read(url: str, _head: str) -> PersonalMergeRead:
    merge_request = GitLabMergeRequest.for_url(url)
    return PersonalMergeRead(merge_request, merge_request.detail(), unresolved_threads(merge_request.discussions()))


def github_read(url: str, head: str) -> PersonalMergeRead:
    pull = GitHubPullRequest.for_url(url)
    asked = bool(pull.head_reviews(head).change_requesters) or pull.forge_review_decision() == "CHANGES_REQUESTED"
    return PersonalMergeRead(pull, pull.detail(), pull.unresolved_threads(), changes_requested=asked)


PERSONAL_READS = {"gitlab": gitlab_read, "github": github_read}
