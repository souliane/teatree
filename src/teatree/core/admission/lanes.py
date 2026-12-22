"""Seat counts and widths shared by admission decisions and status."""

from dataclasses import dataclass
from typing import Self


@dataclass
class LaneBound:
    """A lane's ceiling and seats booked during one admission pass.

    Headroom is local to the pass; the conditional seat write rechecks the ceiling
    because another process cannot see this pass's counter.
    """

    ceiling: int | None = None
    headroom: int | None = None
    admitted: int = 0

    @classmethod
    def from_width(cls, width: int, occupied: int) -> Self:
        return cls(ceiling=width, headroom=max(0, width - occupied))

    def spent(self) -> bool:
        return self.headroom is not None and self.admitted >= self.headroom


@dataclass(frozen=True)
class LaneOccupancy:
    expensive: int
    review: int
    retiring: int
    answering: int = 0
    architectural_review: int = 0
    maintenance: int = 0
    loop: int = 0
    coordinating: int = 0

    @property
    def cheap(self) -> int:
        return self.review + self.retiring

    @property
    def total(self) -> int:
        return (
            self.expensive + self.review + self.retiring + self.answering + self.architectural_review + self.maintenance
        )

    @property
    def shared(self) -> int:
        """What the shared bound counts: a loop or coordinating row sits in its lane too, on a seat of its own."""
        return self.total - self.loop - self.coordinating
