"""The end of a coordinating turn is an event the answer cycle wakes on."""

from unittest.mock import patch

from teatree.core.coordinator_turn import coordinating_turn_ended


def test_a_turn_that_ended_wakes_the_answer_cycle_once() -> None:
    with patch("teatree.loops.coordinator_wake._wake_slack_answer") as wake:
        coordinating_turn_ended.send(sender=None)

    assert wake.call_count == 1
