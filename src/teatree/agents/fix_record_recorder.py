"""Server-side persistence for a fixing agent's returned ``fix_record``.

``core.gates.fix_dod_gate`` blocks every ``kind=fix`` ticket at DELIVERED unless
``ticket.extra['fix_record']`` is complete, or its audited override is recorded. This
module writes that key: the fixing agent returns the record in its result envelope and
the recorder validates and writes it, rather than a CLI taking the agent's word for it.

Two decisions make this safe to add to a schema other overlays consume:

* an ABSENT ``fix_record`` is a NO-OP. An overlay whose agents never emit one keeps its
    behaviour — no new refusal — and its fix-tickets still reach DELIVERED through the
    audited override.
* a record that is ONLY an ``already_fixed`` claim is the no-commit ending: it needs no DoD fields,
    is not stored, and is verified against the worktree HEAD by ``landing_verification``.
* a PRESENT-but-malformed one is REFUSED by name, in the same shape as the other
    envelope refusals, so a dropped record can never read as an absent one. The
    reason is prefixed with the shared :data:`MALFORMED_FIX_RECORD_PREFIX`, which
    ``envelope_refusal.is_recorder_refusal`` classifies — so the malformed case earns
    ``loop.transient_requeue``'s one-shot corrective retry on coding/debugging (the
    fixing phases) instead of paging a human.

Split out of ``attempt_recorder`` rather than inlined: that module sits within a
handful of lines of its module-health LOC cap, the same reason
``reactive_envelope_recorders`` lives beside it.
"""

from typing import cast

from teatree.agents.envelope_refusal import MALFORMED_FIX_RECORD_PREFIX
from teatree.agents.result_schema import AgentResultBlob
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.core.models.fix_record_types import (
    ALREADY_FIXED_SHAPE,
    FIX_RECORD_FIELDS,
    FixRecord,
    already_fixed_claim,
    fix_record_missing_fields,
    is_claim_only,
)

_CLAIM_SHAPE_REFUSAL = (
    f"{MALFORMED_FIX_RECORD_PREFIX}already_fixed must be an object holding a non-blank verified_head and "
    f"evidence, with no other fix_record key beside it: {ALREADY_FIXED_SHAPE}"
)


def record_returned_fix_record(task: Task, result: AgentResultBlob) -> str:
    """Persist *result*'s ``fix_record``; return a refusal reason, or ``""`` when there is none.

    Kind-agnostic on purpose: the gate decides what to READ (only ``kind=fix``), so a
    record emitted on a feature ticket is recorded rather than dropped — correct if
    the ticket is later re-classified — and a malformed one is refused either way.
    A verdict-review phase is left to ``review_envelope_recorder``, which writes it on the
    gated ticket with a merge_safe verdict; its ``task.ticket`` is the reviewer row.
    """
    raw = result.get("fix_record")
    if raw is None or normalize_phase(task.phase) in ENVELOPE_VERDICT_PHASES:
        return ""
    if is_claim_only(raw):
        return "" if all(already_fixed_claim(raw)) else _CLAIM_SHAPE_REFUSAL
    if refusal := fix_record_refusal(raw):
        return refusal
    task.ticket.record_fix_record(cast("FixRecord", raw))
    return ""


def fix_record_refusal(raw: object) -> str:
    """The refusal for a present but incomplete ``fix_record``, or ``""`` when it is complete."""
    missing = fix_record_missing_fields(raw)
    if not missing:
        return ""
    if isinstance(raw, dict) and "already_fixed" in raw:
        return _CLAIM_SHAPE_REFUSAL
    return (
        f"{MALFORMED_FIX_RECORD_PREFIX}these required field(s) are absent or blank: "
        f"{', '.join(missing)}. The fix-record DoD gate consumes all of "
        f"{', '.join(FIX_RECORD_FIELDS)}, so a partial record satisfies nothing — "
        f"return the whole object or omit the key entirely."
    )
