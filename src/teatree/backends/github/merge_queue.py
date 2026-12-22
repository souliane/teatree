"""Where a pull request stands on its base branch's merge queue, and the join that puts it there at one head.

The queue lands the pull request with its own title and description, so a join binds the head and refuses a text the
merge gate did not scan. An entry the queue holds is never enqueued twice, and one the queue removed at this head
waits for a new head: the queue's own checks failed on it, so sending the same commit again would only repeat them.
"""

from dataclasses import dataclass
from typing import Self

from teatree.backends.github.api import api_write
from teatree.backends.github.pull_graphql import pull_request
from teatree.backends.types import dig
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN
from teatree.types import RawAPIDict
from teatree.utils.github_merge_queue import JOIN, LEAVE, join_variables

_STANDING = (
    "id headRefOid isMergeQueueEnabled mergeQueueEntry { id state position } "
    "timelineItems(last: 1, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) "
    "{ nodes { ... on RemovedFromMergeQueueEvent { reason beforeCommit { oid } } } }"
)
#: The entry state in which the queue gave up on the pull request; every other state may still merge it.
_GIVEN_UP = "UNMERGEABLE"


def _text(data: object, *keys: str) -> str:
    value = dig(data, *keys)
    return value if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class QueueStanding:
    pull_id: str
    head: str
    queued_branch: bool
    entry_id: str = ""
    entry_state: str = ""
    removed_at: str = ""
    removal_reason: str = ""

    @classmethod
    def read(cls, slug: str, number: int, *, token: str) -> Self | None:
        """The standing of the pull request, ``None`` when GitHub did not answer every fact it rests on."""
        pull = pull_request(slug, number, _STANDING, token=token)
        if pull is None:
            return None
        pull_id, head, queued = _text(pull, "id"), _text(pull, "headRefOid"), pull.get("isMergeQueueEnabled")
        removals = dig(pull, "timelineItems", "nodes")
        if not pull_id or not head or not isinstance(queued, bool) or not isinstance(removals, list):
            return None
        removed = removals[-1] if removals and isinstance(removals[-1], dict) else {}
        return cls(
            pull_id,
            head,
            queued,
            entry_id=_text(pull, "mergeQueueEntry", "id"),
            entry_state=_text(pull, "mergeQueueEntry", "state"),
            removed_at=_text(removed, "beforeCommit", "oid"),
            removal_reason=_text(removed, "reason"),
        )

    @property
    def car(self) -> RawAPIDict | None:
        """The entry in a merge train car's shape, ``None`` when the pull request is not in the queue."""
        return {"id": self.entry_id, "status": self.entry_state} if self.entry_id else None

    def refusal(self, head: str, *, live_text: str | None, scanned_text: str) -> str:
        """Why the pull request is not put on the queue at *head*; empty when it joins or already rides it."""
        if self.head != head:
            return "the head moved off the commit the merge gate decided"
        if self.entry_state == _GIVEN_UP:
            return "the merge queue cannot merge its entry; it leaves the queue and needs a new head"
        if self.entry_id:
            return ""
        if self.removed_at == head:
            reason = self.removal_reason or "no reason given"
            return (
                f"it left the merge queue at this head without merging ({reason}): merge the base branch into "
                "this branch, fix what the queue's checks report, and push"
            )
        return "" if live_text == scanned_text else TEXT_CHANGED_SINCE_SCAN

    def join_document(self, head: str) -> RawAPIDict:
        return {"query": JOIN, "variables": join_variables(self.pull_id, head)}

    def join(self, head: str, *, token: str) -> None:
        if not self.entry_id:
            api_write("graphql", self.join_document(head), method="GRAPHQL", token=token)

    def leave_queue(self, *, token: str) -> None:
        api_write(
            "graphql", {"query": LEAVE, "variables": {"pullRequestId": self.pull_id}}, method="GRAPHQL", token=token
        )
