"""The one sender of a GitLab merge-request approval, whoever approves.

The writer's verb, the operator's own command and a personal instance's own login each approve through
:meth:`MergeRequestApproval.send` over their own transport. Each hands it the merge request read right before the
write, and an approval goes out only on an open one (:func:`not_open_refusal`). Each counts it landed on a 2xx only
(:func:`~teatree.utils.write_landing.write_landed`) and words a landed approval its read-back does not show one way
(:func:`lagging_approval`).
The personal instance's approval is the one the review gate decided, marked so the write guard admits it and no other
owner approval.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from teatree.core.intake.forge_payload import head_sha
from teatree.core.merge.bound_token import gated_owner_approval
from teatree.types import RawAPIDict


class ApprovalPost[R](Protocol):
    def __call__(self, endpoint: str, payload: RawAPIDict = ..., /) -> R: ...


class MergeRequestNotOpenError(Exception):
    """The merge request read right before an approval is not open, so nothing was written."""


def not_open_refusal(detail: RawAPIDict) -> str:
    """Why the merge request *detail* reads is no open one a person may act on, ``""`` when it is open and no draft."""
    return "" if detail.get("state") == "opened" and detail.get("draft") is False else "the merge request is not open"


def open_merge_request_head(detail: RawAPIDict) -> str:
    return "" if not_open_refusal(detail) else head_sha(detail).strip()


def lagging_approval(unread: type[Exception] | None = None) -> str:
    """How every approver words an approval GitLab accepted that its read-back does not show; it stays landed."""
    return (
        "it does not show on the merge request yet" if unread is None else f"reading it back failed ({unread.__name__})"
    )


@dataclass(frozen=True, slots=True)
class MergeRequestApproval:
    """The approval of merge request *iid* under *project_path* (``projects/<id or encoded path>``), of *head*."""

    project_path: str
    iid: int
    head: str = ""

    def send[R](self, post: ApprovalPost[R], *, read: Callable[[], RawAPIDict], as_owner_of: str = "") -> R:
        """POST it over *post* once *read*, the merge request read right before, shows it open.

        *as_owner_of* names the project (canonical path) when the owner's own login sends it.
        """
        if refusal := not_open_refusal(read()):
            raise MergeRequestNotOpenError(refusal)
        if not as_owner_of:
            return self._post(post)
        with gated_owner_approval(as_owner_of, self.iid, self.head):
            return self._post(post)

    def _post[R](self, post: ApprovalPost[R]) -> R:
        endpoint = f"{self.project_path}/merge_requests/{self.iid}/approve"
        return post(endpoint, {"sha": self.head}) if self.head else post(endpoint)
