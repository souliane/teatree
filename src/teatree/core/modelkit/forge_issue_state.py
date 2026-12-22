"""What the forge reports about an issue: open or closed, reopened, and why a close is made."""

from dataclasses import dataclass
from enum import StrEnum


class IssueReopenState(StrEnum):
    """Whether an issue was closed and then REOPENED, per the forge's own payload.

    Three-valued because "the issue is open" alone cannot answer it: a delivered
    ticket whose issue simply never closed is open too, and reviving that one
    re-does work the factory already shipped. ``UNKNOWN`` is the fail-CLOSED
    value — a fetch error, an error payload, or a forge whose issue payload
    carries no reopen marker at all — and no caller may act on it.
    """

    REOPENED = "reopened"
    NOT_REOPENED = "not_reopened"
    UNKNOWN = "unknown"


class IssueCloseReason(StrEnum):
    """Why an issue is closed — the forge's own two reasons, and no others.

    ``COMPLETED`` claims the work was done, so the close facade refuses it unless a delivered
    ticket or a merged closing pull request covers the issue. A GitLab issue has no close
    reason; its host accepts and ignores the value.
    """

    COMPLETED = "completed"
    NOT_PLANNED = "not_planned"


@dataclass(frozen=True)
class IssueClose:
    """What a close says and why: the rationale for the description, the forge reason, and the audit label."""

    rationale: str
    reason: IssueCloseReason
    action: str = "issue_close_rationale"


class IssueOpenState(StrEnum):
    """Whether the forge reports an ISSUE as open or closed, per its own payload.

    Three-valued for the same reason as :class:`IssueReopenState`: ``UNKNOWN`` is the
    fail-CLOSED value — a fetch error, an error payload, an unresolvable host, a state
    string no forge teatree speaks to uses — and no caller may retire a ticket on it,
    because a board that believes an unreachable forge closed an issue retires live
    work.
    """

    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"
