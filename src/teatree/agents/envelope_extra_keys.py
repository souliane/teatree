"""Unknown result keys are dropped, not refused, only on review phases: a stray key there steers no write."""

from typing import cast

from teatree.agents.result_schema import RESULT_JSON_SCHEMA, AgentResultBlob, JSONSchema
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase

UNEXPECTED_KEYS_PREFIX = "Agent result contains unexpected keys: "

_TOP_LEVEL = cast("dict[str, JSONSchema]", RESULT_JSON_SCHEMA.get("properties", {}))


def _names_below(node: object) -> set[str]:
    if isinstance(node, dict):
        declared = node.get("properties")
        names = set(declared) if isinstance(declared, dict) else set()
        return names.union(*(_names_below(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(_names_below(item) for item in node))
    return set()


# Names the schema knows one level down are misplaced fields, refused by name; analysis is filed by the alias.
_MISPLACED_FIELDS = frozenset(_names_below(list(_TOP_LEVEL.values())) - _TOP_LEVEL.keys() - {"analysis"})


def unexpected_keys(result: AgentResultBlob) -> list[str]:
    return sorted(set(result) - _TOP_LEVEL.keys())


def without_unexpected_review_keys(result: AgentResultBlob, phase: str) -> tuple[AgentResultBlob, list[str]]:
    droppable = unexpected_keys(result) if normalize_phase(phase) in VERDICT_REVIEW_PHASES else []
    dropped = [key for key in droppable if key not in _MISPLACED_FIELDS]
    return {key: value for key, value in result.items() if key not in dropped}, dropped


def with_dropped_keys(error: str, dropped: list[str]) -> str:
    return f"{error}; {UNEXPECTED_KEYS_PREFIX}{', '.join(dropped)}" if dropped else error
