"""A GitHub PR's conversation notes and submitted reviews; every write goes through the one write entry."""

from typing import cast

from teatree.backends.github.api import api_get_paginated, api_write
from teatree.backends.types import dig
from teatree.core.backend_protocols import PrReview, PrReviewComment
from teatree.core.modelkit.finding_anchor import is_line_anchored
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.review.summary_bullet import summary_bullet
from teatree.types import RawAPIDict
from teatree.utils.unified_diff import is_shown_line

_RESOLVE_THREAD = (
    "mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { thread { id isResolved } } }"
)


def _object(data: object) -> RawAPIDict:
    return cast("RawAPIDict", data) if isinstance(data, dict) else {}


class GitHubPrNotes:
    def __init__(self, token: str) -> None:
        self._token = token

    @staticmethod
    def list_discussions(*, repo: str, pr_iid: int) -> list[RawAPIDict]:
        """GitHub has no GitLab-style discussions; review threads are :meth:`GitHubCodeHost.list_review_threads`."""
        _ = (repo, pr_iid)
        return []

    def resolve_thread(self, *, thread_id: str) -> RawAPIDict:
        body = {"query": _RESOLVE_THREAD, "variables": {"threadId": thread_id}}
        thread = dig(
            api_write("graphql", body, method="GRAPHQL", token=self._token), "data", "resolveReviewThread", "thread"
        )
        if not isinstance(thread, dict) or thread.get("id") != thread_id or thread.get("isResolved") is not True:
            msg = "Review thread resolution not confirmed"
            raise RuntimeError(msg)
        return cast("RawAPIDict", thread)

    def post_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        endpoint = f"repos/{repo}/issues/{pr_iid}/comments"
        return _object(api_write(endpoint, {"body": body}, method="POST", token=self._token))

    def update_comment(self, *, repo: str, comment_id: int, body: str) -> RawAPIDict:
        endpoint = f"repos/{repo}/issues/comments/{comment_id}"
        return _object(api_write(endpoint, {"body": body}, method="PATCH", token=self._token))

    def find_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        reviews = api_get_paginated(f"repos/{repo}/pulls/{pr_iid}/reviews?per_page=100", token=self._token)
        return any(marker in str(review.get("body") or "") for review in reviews)

    def file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str | None]:
        endpoint = f"repos/{repo}/pulls/{pr_iid}/files?per_page=100"
        return ForgeDiff(lambda: api_get_paginated(endpoint, token=self._token)).patches()

    def submit_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        """One review: each comment on a line the diff shows inline, every other one as a bullet of its body."""
        anchored = any(is_line_anchored(item.path, item.line) for item in review.comments)
        diffs = self.file_diffs(repo=repo, pr_iid=pr_iid) if anchored else {}
        inline: list[PrReviewComment] = []
        listed = [review.body] if review.body.strip() else []
        for item in review.comments:
            if is_shown_line(diffs.get(item.path), item.line):
                inline.append(item)
            else:
                listed.append(summary_bullet(item.path, item.body, line=item.line))
        body = "\n".join(listed)
        payload: RawAPIDict = {
            "commit_id": review.commit_sha,
            "body": "\n\n".join(part for part in (body, review.marker) if part),
            "event": "COMMENT",
            "comments": [{"path": item.path, "line": item.line, "side": "RIGHT", "body": item.body} for item in inline],
        }
        return _object(api_write(f"repos/{repo}/pulls/{pr_iid}/reviews", payload, method="POST", token=self._token))
