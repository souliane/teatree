"""The refusal of a testing result tells the agent the rule the testing prompt states."""

from teatree.agents import coding_prompt
from teatree.core.models.testing_refusal import refusal_text


def test_a_failure_the_base_branch_shares_stays_in_the_record_and_goes_to_the_reviewer() -> None:
    refusal = refusal_text(["no entry in tests_run"])
    prompt = " ".join(coding_prompt._TESTING_SLOT_LINES)

    for rule in ("merge_base_passed", "tested_heads", "passed: false", "goes to the reviewer"):
        assert rule in refusal
        assert rule in prompt
    assert "leave it out" not in refusal
