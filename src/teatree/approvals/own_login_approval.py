"""A personal instance with no forge writer approves a colleague's merge request with its own login, the owner's.

Only the approval the review gate decided goes out, through the one approval sender
(``backends.gitlab.merge_request_approval``): it is marked for its project, merge request and head, and the write
guard refuses every other approval.
"""

import logging
from dataclasses import dataclass

import httpx

from teatree.approvals.colleague_consent import ColleagueApproval
from teatree.approvals.owner_approval import mr_authorship
from teatree.backends.gitlab.merge_request_approval import MergeRequestNotOpenError, lagging_approval
from teatree.forge_client.gitlab_merge_request import (
    GitLabMergeRequest,
    MergeRequestUnreadableError,
    approved_by,
    username,
)
from teatree.forge_writes.bot_authored_repos import Authorship
from teatree.utils.pr_ref import PrRef
from teatree.utils.write_landing import write_landed

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OwnLoginApproval:
    merge_request: GitLabMergeRequest
    owner: str

    def approve_colleague(self, ref: PrRef, head: str) -> str:
        """``""`` once GitLab took the owner's approval of *head*, else why it did not land."""
        try:
            login = self.merge_request.current_username()
            author = username(self.merge_request.detail().get("author"))
        except (httpx.HTTPError, MergeRequestUnreadableError) as unreadable:
            kind = type(unreadable).__name__
            return f"the instance's login or the author could not be read ({kind}); nothing written"
        if login.casefold() != self.owner.casefold():
            return f"this instance's login {login!r} is not the owner {self.owner!r}; nothing was written"
        if login.casefold() == author.casefold():
            return f"the approving account {login!r} is the author of this merge request; nothing written"
        human_factory = mr_authorship(self.merge_request) is Authorship.HUMAN_AUTHORED
        approval = ColleagueApproval(ref.slug, ref.pr_id, login, human_factory=human_factory)
        return approval.run(lambda _consent: self._post(head))

    def _post(self, head: str) -> tuple[str, int]:
        """Approve *head*; a POST GitLab took is landed, whatever reading it back shows."""
        try:
            status = self.merge_request.approve_as_the_owner(head)
        except MergeRequestNotOpenError as closed:
            return f"{closed}; nothing was written", 1
        except (httpx.HTTPError, MergeRequestUnreadableError) as failed:
            return f"the approval was not written ({type(failed).__name__}: {failed})", 1
        if not write_landed(status):
            return f"GitLab answered HTTP {status} to the approval", 1
        approved = f"OK approved !{self.merge_request.iid}"
        if lag := self._lag():
            logger.warning("approval of !%s landed (HTTP %s); %s", self.merge_request.iid, status, lag)
            return f"{approved}; {lag}", 0
        return approved, 0

    def _lag(self) -> str:
        """``""`` once the owner's approval reads back, else how the landed approval lags."""
        try:
            shown = self.owner.casefold() in {name.casefold() for name in approved_by(self.merge_request.approvals())}
        except (httpx.HTTPError, MergeRequestUnreadableError) as unread:
            return lagging_approval(type(unread))
        return "" if shown else lagging_approval()
