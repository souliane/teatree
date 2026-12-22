"""Persisted keys a factory smoke run leaves on the ticket that delivers it."""

from typing import TypedDict


class TicketSmokeExtra(TypedDict, total=False):
    #: The factory smoke run this ticket delivers, and the fix issues filed from its rubric once it merged.
    smoke_run: str
    smoke_fixes_filed: list[str]
    #: What the run's final rubric says, kept until its scorecard is posted (``smoke.smoke_scorecard.OUTCOME_KEY``).
    smoke_outcome: dict[str, object]
    smoke_score: int | float
