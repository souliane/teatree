"""Marker prefixes shared by the card producers and the coordinator's answer reader."""

from teatree.types import AdminCardKind, card_marker

COORDINATOR_RUN = "coordinator"
AGENT_RUN = "agent"
CRITICAL_WORKFLOW_PREFIX = "factory-critical-workflows:"
INERT_GATE_PREFIX = "inert-gate:"
REFUSAL_MARKER_PREFIX = "factory-intake-refusal:"
REVIEW_HELD_PREFIX = "own-mr-review-held:"


def decision_prefix(run: str, decision: str = AdminCardKind.IRREVERSIBLE) -> str:
    return card_marker(decision.removesuffix(":"), f"{run}:")
