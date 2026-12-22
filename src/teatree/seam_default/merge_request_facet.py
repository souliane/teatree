"""The review hooks the instance answers from a live merge request: its approval, its train car, a held auto-merge."""

import logging
from typing import TYPE_CHECKING

import httpx

from teatree.core.overlays.review import ReviewHooks
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.forge_client.github_pull_request import GitHubPullRequest
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest

logger = logging.getLogger(__name__)


def _answer[T](url: str, read: "Callable[[GitHubPullRequest | GitLabMergeRequest], T]") -> T:
    """*read* of the live merge request at *url* on its own forge; :class:`ForgeHeadUnreadableError` when unanswered."""
    from teatree.forge_client.github_pull_request import request_at
    from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError

    try:
        return read(request_at(url))
    except (MergeRequestUnreadableError, httpx.HTTPError) as unread:
        msg = f"{type(unread).__name__}: {unread}"
        raise ForgeHeadUnreadableError(msg) from unread


class MergeRequestHooks(ReviewHooks):
    @staticmethod
    def approved_at_head(url: str, head: str) -> str:
        """The colleague whose approval of *head* counts here, ``""`` when none does; an unanswered read raises."""
        from teatree.approvals.colleague_approval import colleague_approver_at

        return _answer(url, lambda request: colleague_approver_at(request, head))

    @staticmethod
    def train_car(url: str) -> str | None:
        """The id of the request's merge train car or merge queue entry; ``""`` when it has none, ``None`` unread."""
        from teatree.core.merge.train_scan import car_id

        try:
            return car_id(_answer(url, lambda request: request.train_car()))
        except ForgeHeadUnreadableError as unread:
            logger.warning("the train car of %s could not be read (%s)", url, unread)
            return None

    @staticmethod
    def armed_merge(url: str) -> str:
        from teatree.merge_gates.merge_e2e import release_armed_merge

        return release_armed_merge(url)
