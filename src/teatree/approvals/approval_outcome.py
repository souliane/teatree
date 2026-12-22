"""What the server did about the owner's approval of one merge request, why, and what the loop signals about it."""

from dataclasses import dataclass
from typing import Self

from teatree.core.review.mr_outcome import ApprovalState
from teatree.loop.scanners.base import ScanSignal


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """The approval's state with its reason; *waits_on_review* marks one held only for a clean review at the head."""

    state: ApprovalState
    reason: str = ""
    signals: tuple[ScanSignal, ...] = ()
    waits_on_review: bool = False

    @classmethod
    def not_attempted(cls, reason: str, *, waits_on_review: bool = False) -> Self:
        return cls(ApprovalState.NOT_ATTEMPTED, reason, waits_on_review=waits_on_review)

    @property
    def landed(self) -> bool:
        return self.state is ApprovalState.LANDED


__all__ = ["ApprovalOutcome"]
