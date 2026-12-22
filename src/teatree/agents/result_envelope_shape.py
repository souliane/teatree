"""Whether an agent's result envelope parses as one JSON object carrying only the schema's keys."""

import json

from teatree.agents.envelope_extra_keys import UNEXPECTED_KEYS_PREFIX, unexpected_keys
from teatree.agents.envelope_refusal import UNPARSEABLE_ENVELOPE_PREFIX
from teatree.agents.result_schema import AgentResultBlob
from teatree.agents.result_schema_owner_stop import owner_stop_error
from teatree.agents.runner_result import ResultEnvelopeError
from teatree.core.modelkit.owner_stop_misfits import MisfitAction, owner_stop_misfit


def parse_result_envelope(raw: str) -> AgentResultBlob:
    """Parse a JSON result object, raising :class:`ResultEnvelopeError` otherwise.

    Accepts the exact envelope shape ``run_agent`` parses out of the agent
    text: a single JSON object whose keys are the
    :data:`~teatree.agents.result_schema.RESULT_JSON_SCHEMA` fields
    (``summary``, ``files_modified``, ``needs_user_input`` …). A non-object
    payload is rejected up front so a malformed hand-off never silently
    completes a task on an empty result.
    """
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        msg = f"{UNPARSEABLE_ENVELOPE_PREFIX}{exc}"
        raise ResultEnvelopeError(msg) from exc
    if not isinstance(parsed, dict):
        msg = "result must be a JSON object"
        raise ResultEnvelopeError(msg)
    return parsed


def validate_result_keys(result: AgentResultBlob) -> str:
    """An error if *result* carries keys outside the schema, or an owner stop that is not a complete card.

    The single validation seam for every agent result — the headless driver and
    ``record-attempt`` both land here. The ``additionalProperties: false`` rule and
    the one closed enum are enforced (no full JSON-Schema dependency).
    """
    return result_keys_error(result, owner_stop_misfit(result) if "user_input_kind" in result else None)


def result_keys_error(result: AgentResultBlob, misfit: MisfitAction | None) -> str:
    if unexpected := unexpected_keys(result):
        return f"{UNEXPECTED_KEYS_PREFIX}{', '.join(unexpected)}"
    return owner_stop_error(result, misfit)
