"""The text restated to a compacted session is capped to the input limit and keeps the newest directions."""

from teatree.agents.live_framing import MAX_INPUT_BYTES, frame_restated_directions


def test_a_restatement_over_the_input_limit_drops_the_oldest_directions_and_keeps_the_order() -> None:
    newest = ["b" * (MAX_INPUT_BYTES // 2), "c" * (MAX_INPUT_BYTES // 2)]
    framed = frame_restated_directions(["a" * 10, *newest])

    listed = [line for line in framed.splitlines() if line.startswith("- ")]
    assert listed == [f"- {direction}" for direction in newest]
