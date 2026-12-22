"""What an auto-scheduled e2e task is asked to run: the changed specs, a missing spec and the specs testing deferred."""

from typing import TYPE_CHECKING

from teatree.core.modelkit.e2e_lane import own_build_on
from teatree.core.modelkit.testing_findings import DEFERRED_SPECS_KEY

if TYPE_CHECKING:
    from teatree.core.models.e2e_gate_inputs import GateInputs
    from teatree.core.models.ticket import Ticket

_E2E_REASON = "Auto-scheduled e2e — run the specs against the changed behaviour, then post the evidence"
_WRITE_THE_SPEC = (
    ". The change edits runtime frontend code and no e2e spec: write the spec that proves it, run it {where}, "
    "and post its test plan"
)


def e2e_task_reason(ticket: "Ticket", inputs: "GateInputs | None") -> str:
    specs = (ticket.extra or {}).get(DEFERRED_SPECS_KEY)
    names = [str(name) for name in specs] if isinstance(specs, list) else []
    deferred = f". The testing slot could not run these specs, so run them here: {', '.join(names)}" if names else ""
    legs = () if inputs is None else inputs.required_legs
    if inputs is not None and inputs.unread_requirements:
        return f"{_E2E_REASON}{deferred}. {inputs.unread_requirements}"
    if inputs is not None and inputs.lacks_a_spec:
        return f"{_E2E_REASON}{deferred}{_WRITE_THE_SPEC.format(where=own_build_on(inputs.counting))}"
    changed = ". The change edits these e2e specs, run each on this merge request's own build: " if legs else ""
    return f"{_E2E_REASON}{deferred}{changed}{'; '.join(leg.label for leg in legs)}"
