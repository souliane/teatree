"""A positive caller ``max_turns`` still wins over the ``pydantic_ai`` lane's own request ceiling."""

from teatree.agents.harness_options import HarnessOptions


def test_positive_caller_max_turns_still_wins_over_the_lane_default() -> None:
    assert HarnessOptions(max_turns=3).max_turns == 3
    assert HarnessOptions(max_turns=0).max_turns == 0
