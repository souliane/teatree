"""Every agent turn is built with a message buffer above the SDK default: the cap lives in the patches, not in a helper."""

import pytest

from teatree.agents.one_shot import OneShotSpec, _clean_room_options
from teatree.agents.runner import _build_options
from tests._session_guard_fixtures import guarded_task

THIRTY_TWO_MIB = 32 * 1024 * 1024


@pytest.mark.django_db
class TestEveryAgentTurnIsBuiltWithAThirtyTwoMibMessageBuffer:
    def test_a_dispatched_attempt(self) -> None:
        options = _build_options(guarded_task(), "ctx", phase="coding", skills=[])

        assert options.max_buffer_size == THIRTY_TWO_MIB

    def test_a_one_shot_turn(self) -> None:
        assert _clean_room_options(OneShotSpec(system_prompt="x")).max_buffer_size == THIRTY_TWO_MIB
