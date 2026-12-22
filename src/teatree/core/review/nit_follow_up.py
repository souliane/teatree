"""One review nit, and the error the nit lane raises."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NitPoint:
    file: str
    line: int
    summary: str
    permalink: str = ""


class NitLaneError(RuntimeError):
    pass


class NitForgeUnreadableError(NitLaneError):
    """The forge named no host, no head or no state for the merge request, so the nits wait and the owner is told."""

    head_unreadable: bool = False
