"""The persisted shapes an own merge request's fix rounds keep on its ticket."""

from typing import TypedDict


class FindingsRoundStop(TypedDict):
    head: str
    at: str


class TicketFixRoundExtra(TypedDict, total=False):
    overlap_refusal: str
    #: Per merge request URL, the head its review-findings rounds stopped at and when.
    findings_round_stop: dict[str, FindingsRoundStop]
    #: Per merge request URL, the held live head a push met and the verdict the board shows (``head``, ``line``).
    approved_head_pushes: dict[str, dict[str, str]]
