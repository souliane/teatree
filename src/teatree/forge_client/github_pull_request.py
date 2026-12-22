"""A GitHub pull request as the worker reads it to sign a receipt: its detail, changed files and approvals at a head.

The token is the identity ladder's reading pick for the repository: the bot's, the App's read token, or in
personal mode the person's own. Every unreadable answer raises :class:`MergeRequestUnreadableError`.
"""

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self
from urllib.parse import quote

import httpx

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.merge_checks import required_reviews
from teatree.backends.github.merge_queue import QueueStanding
from teatree.backends.github.pr_reads import pr_ref
from teatree.backends.github.pull_detail import HeadReviews, account_of, head_reviews, pull_detail
from teatree.backends.github.pull_graphql import pull_request
from teatree.backends.github.review_threads import count_unresolved_review_threads
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, MergeRequestUnreadableError, colleague_login
from teatree.forge_identity.api import read_token
from teatree.forge_identity.types import RefusalError
from teatree.types import RawAPIDict
from teatree.utils.forge import forge_from_remote
from teatree.utils.run import CommandFailedError

_UNREADABLE = (CommandFailedError, httpx.HTTPError, ValueError, TypeError)


@dataclass(frozen=True, slots=True)
class GitHubPullRequest:
    url: str
    project: str
    iid: int
    token: str = field(repr=False)

    @classmethod
    def for_url(cls, url: str) -> Self:
        if (parsed := pr_ref(url)) is None:
            raise MergeRequestUnreadableError(url, "pull request address")
        project, number = parsed
        try:
            token = read_token(project, forge="github")
        except RefusalError as exc:
            raise MergeRequestUnreadableError(url, "reading login") from exc
        return cls(url, project, number, token)

    @property
    def slug(self) -> str:
        return self.project

    def detail(self) -> RawAPIDict:
        try:
            pull = api_get(f"repos/{self.project}/pulls/{self.iid}", token=self.token)
        except _UNREADABLE as exc:
            raise MergeRequestUnreadableError(self.url, "pull request") from exc
        if not isinstance(pull, dict):
            raise MergeRequestUnreadableError(self.url, "pull request")
        return pull_detail(pull)

    def changes(self) -> list[RawAPIDict]:
        return self._listed("files", "changed files")

    def versions(self) -> list[RawAPIDict]:
        """The pushes, oldest first: the opening, then every commit made after it (GitHub records no push times)."""
        opened = str(self.detail()["created_at"])
        made = [str(commit["commit"]["committer"]["date"]) for commit in self._listed("commits", "commits")]
        return [{"created_at": moment} for moment in [opened, *sorted(moment for moment in made if moment > opened)]]

    def head_pushed_at(self, head: str) -> datetime:
        """When *head* last became the tip of the pull request's branch, by GitHub's own record of the branch."""
        branch = quote(f"refs/heads/{self.detail()['source_branch']}")
        moves = self._read_all("activity", "pushes", query=f"ref={branch}&")
        arrived = [datetime.fromisoformat(str(move["timestamp"])) for move in moves if move.get("after") == head]
        if not arrived:
            raise MergeRequestUnreadableError(self.url, f"push of head {head[:8]}")
        return max(arrived)

    def reviewer_action_times(self, *, ours: Collection[str]) -> list[datetime]:
        """When each colleague reviewed, commented on a line or commented on the pull request."""
        said = [
            *((review, "submitted_at") for review in self._listed("reviews", "reviews")),
            *((comment, "created_at") for comment in self._listed("comments", "review comments")),
            *((comment, "created_at") for comment in self._conversation()),
        ]
        return [
            datetime.fromisoformat(str(entry[when]))
            for entry, when in said
            if entry.get(when) and colleague_login(account_of(entry), ours=ours)
        ]

    def approvers_at(self, head: str) -> frozenset[str]:
        """The writers whose standing review approves *head*, bar a bot account."""
        return frozenset(login for login in self.head_reviews(head).approvers if not login.endswith("[bot]"))

    def head_reviews(self, head: str) -> HeadReviews:
        return head_reviews(self._listed("reviews", "reviews"), head)

    def forge_review_decision(self) -> str:
        """GitHub's own verdict on the reviews (``APPROVED``, ``CHANGES_REQUESTED``, ...); ``""`` when none applies."""
        if (pull := pull_request(self.project, self.iid, "reviewDecision", token=self.token)) is None:
            raise MergeRequestUnreadableError(self.url, "review decision")
        return str(pull.get("reviewDecision") or "")

    def required_reviews(self) -> int:
        """How many approving reviews the base branch requires; none on a plan without branch protection."""
        base = str(self.detail().get("target_branch") or "")
        if (required := required_reviews(self.project, base, token=self.token) if base else None) is None:
            raise MergeRequestUnreadableError(self.url, "required review count")
        return required

    def train_car(self) -> RawAPIDict | None:
        """The pull request's merge queue entry in a train car's shape, ``None`` when it is not in the queue."""
        if (standing := QueueStanding.read(self.project, self.iid, token=self.token)) is None:
            raise MergeRequestUnreadableError(self.url, "merge queue entry")
        return standing.car

    def unresolved_threads(self) -> int:
        counted = count_unresolved_review_threads(repo=self.project, pr_iid=self.iid, token=self.token)
        if counted is None:
            raise MergeRequestUnreadableError(self.url, "review threads")
        return counted

    def _listed(self, what: str, described: str) -> list[RawAPIDict]:
        return self._read_all(f"pulls/{self.iid}/{what}", described)

    def _conversation(self) -> list[RawAPIDict]:
        return self._read_all(f"issues/{self.iid}/comments", "comments")

    def _read_all(self, path: str, described: str, *, query: str = "") -> list[RawAPIDict]:
        endpoint = f"repos/{self.project}/{path}?{query}per_page=100"
        try:
            listed = api_get_paginated(endpoint, token=self.token, strict=True)
        except _UNREADABLE as exc:
            raise MergeRequestUnreadableError(self.url, described) from exc
        return listed


def request_at(url: str) -> GitHubPullRequest | GitLabMergeRequest:
    """The live pull or merge request at *url*, read from its own forge."""
    return GitHubPullRequest.for_url(url) if forge_from_remote(url) == "github" else GitLabMergeRequest.for_url(url)
