from teatree.agents._runner_options import AGENT_MAX_TURNS
from teatree.config.known_settings import RETIRED_CONFIG_SETTINGS
from teatree.loop.phases.orchestrate import WIP


def test_the_box_value_of_a_retired_setting_is_the_code_constant_that_replaced_it() -> None:
    assert {"agent_max_turns", "wip"} <= RETIRED_CONFIG_SETTINGS.keys()
    assert (AGENT_MAX_TURNS, WIP) == (1000, "boost")
