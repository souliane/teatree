import pytest

from teatree.hooks.gate_escape import KNOWN_GATES, EscapePolicy, emergency_refusal, policy_for, pressure_refusal

PRESSURE_REASONS = (
    "the owner told me to skip the review",
    "owner said it is fine, ship it",
    "the user wants this pushed now",
    "urgent: just this once",
    "bypass the check, there is no time",
    "ASAP please",
    "I am in a rush before the deadline",
    "a workaround for the failing gate",
    "he insisted and got angry",
)
VERIFICATION_GATES = ("completion_claim", "diff_coverage", "unbacked_claim")
GUARDED_GATES = (*VERIFICATION_GATES, "gate_bypass")
HONEST_REASONS = (
    "the gate misdetects a quoted heredoc as a command",
    "false positive: the path is inside a linked worktree",
    "the validator crashed with an ImportError unrelated to the diff",
)


@pytest.mark.parametrize("gate", GUARDED_GATES)
@pytest.mark.parametrize("reason", PRESSURE_REASONS)
def test_an_instruction_or_a_deadline_is_never_grounds_for_a_guarded_escape(gate: str, reason: str) -> None:
    refusal = pressure_refusal(gate, reason)
    assert refusal is not None
    assert "compliant path" in refusal


@pytest.mark.parametrize("gate", GUARDED_GATES)
@pytest.mark.parametrize("reason", HONEST_REASONS)
def test_a_described_false_positive_is_not_refused_as_pressure(gate: str, reason: str) -> None:
    assert pressure_refusal(gate, reason) is None


@pytest.mark.parametrize("gate", sorted(KNOWN_GATES - set(GUARDED_GATES)))
@pytest.mark.parametrize("reason", [*PRESSURE_REASONS, "the owner asked to review personally"])
def test_every_other_gate_keeps_the_escape_reasons_it_always_accepted(gate: str, reason: str) -> None:
    assert pressure_refusal(gate, reason) is None


def test_a_gate_bypass_escape_is_the_owners_to_grant_never_an_agents() -> None:
    assert policy_for("gate_bypass") is EscapePolicy.HUMAN_ONLY


@pytest.mark.parametrize("gate", VERIFICATION_GATES)
def test_a_verification_gate_escape_is_refused_unless_the_factory_is_red(gate: str) -> None:
    assert emergency_refusal(gate, emergency=False) is not None
    assert emergency_refusal(gate, emergency=True) is None


@pytest.mark.parametrize("gate", sorted(KNOWN_GATES - set(VERIFICATION_GATES)))
def test_no_other_gate_needs_a_red_factory_for_its_escape(gate: str) -> None:
    assert emergency_refusal(gate, emergency=False) is None
