"""The forge surfaces a code-host replier posts through, typed by capability so ``core`` imports no backend."""

from typing import Protocol

from teatree.types import RawAPIDict


class _ProjectInfoLike(Protocol):
    project_id: int


class GitLabNoteClient(Protocol):
    """The GitLab REST surface the GitLab replier needs to post an MR note."""

    def resolve_project(self, repo_path: str) -> _ProjectInfoLike | None: ...  # pragma: no branch

    def post_json(self, endpoint: str, payload: RawAPIDict | None = None) -> RawAPIDict | None: ...  # pragma: no branch


class GitHubCommentClient(Protocol):
    """The GitHub host's comment post, which writes through the write route table."""

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict: ...  # pragma: no branch
