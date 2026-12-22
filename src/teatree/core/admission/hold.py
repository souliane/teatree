"""Where an admission hold comes from, as a value: callers decide on the source, never on the refusal's wording."""

import enum

from teatree.core.admission.claim_schema_skew import code_behind_schema, schema_behind_code
from teatree.core.managers_task_claim import claim_admission_block_reason, drain_block_reason


class AdmissionHold(enum.StrEnum):
    RESTARTING = "restarting"
    PAUSED = "paused"
    MACHINE = "machine"
    TOKENS = "tokens"
    UNREADABLE = "unreadable"


def claim_block_hold() -> AdmissionHold | None:
    """The claim block as a source: a worker going away or a schema skew is a restart, any other block a pause."""
    if drain_block_reason() or schema_behind_code() or code_behind_schema():
        return AdmissionHold.RESTARTING
    return AdmissionHold.PAUSED if claim_admission_block_reason() else None


def guard_hold(*, blocked: AdmissionHold | None, peril: bool, tokens: bool) -> AdmissionHold | None:
    """The source of the guard brake, in the order the guard itself reads them: claim block, peril, tokens."""
    if blocked is not None:
        return blocked
    if peril:
        return AdmissionHold.MACHINE
    return AdmissionHold.TOKENS if tokens else None


__all__ = ["AdmissionHold", "claim_block_hold", "guard_hold"]
