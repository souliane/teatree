"""A landing round starts or settles from the command a person or the coordinator runs, or the loop's one trigger."""

from tests.conformance._src_tree import calling_sites

START_HOME = "teatree/core/management/commands/_landing_round_start.py"


def test_a_round_starts_only_from_the_command_and_the_loops_entry() -> None:
    assert sorted(calling_sites("start_landing_round")) == sorted(
        ["teatree/core/management/commands/landing_round.py", START_HOME]
    )


def test_a_round_settles_only_from_the_command_and_the_loops_entry() -> None:
    assert sorted(calling_sites("settle_rounds")) == sorted(
        ["teatree/core/management/commands/landing_round.py", START_HOME]
    )


def test_the_loop_trigger_is_the_one_automatic_caller() -> None:
    assert calling_sites("land_ready_rounds") == ["teatree/started_tickets/landing_round_trigger.py"]


def test_the_seam_hands_the_trigger_to_the_loop_and_nothing_else_builds_it() -> None:
    assert calling_sites("LandingRoundTrigger") == ["teatree/seam_default/runtime_facet.py"]
