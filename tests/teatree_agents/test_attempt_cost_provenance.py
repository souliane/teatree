from typing import Any

import pytest
from claude_agent_sdk import ResultMessage

from teatree.agents.runner_usage import _attempt_usage


@pytest.mark.parametrize(
    ("flags", "expected", "estimated"),
    [
        ({"cost_usd": None, "cost_is_estimated": True}, None, True),
        ({"cost_is_estimated": True}, 9.0, True),
        ({}, 9.0, False),
        ({"cost_usd": 9.0, "cost_is_estimated": False}, 9.0, False),
        ({"cost_is_estimated": "true"}, 9.0, False),
    ],
)
def test_the_real_attempt_reader_keeps_cost_provenance_and_measured_counts(
    flags: dict[str, object], expected: float | None, *, estimated: bool
) -> None:
    identity: dict[str, Any] = {"claude-opus-5-5": {}}
    result = ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="synthetic-cost-contract",
        total_cost_usd=9.0,
        usage={"input_tokens": 3, "output_tokens": 1, **flags},
        model_usage=identity,
    )

    observed = _attempt_usage(result)

    assert observed.input_tokens == 3
    assert observed.output_tokens == 1
    assert not observed.usage_unknown
    assert observed.cost_usd == expected
    assert observed.cost_is_estimated is estimated
