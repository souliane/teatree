from typing import TypedDict


class WantedVerdictRecord(TypedDict, total=False):
    """The stored pre-start verdict of a ticket (``ticket_wanted_record``), an undecided or failed check included."""

    proof_version: int
    proof_repositories: list[str] | None
    default_branch_proof: bool
    verdict: str
    target: str
    reason: str
    evidence: list[str]
    key: str
    still_needed: str
    done: list[str]
    missing: list[str]
    blockers: list[str]
    unchecked: list[str]
    failed: bool
    overruled_by: str
    confirmed: bool
