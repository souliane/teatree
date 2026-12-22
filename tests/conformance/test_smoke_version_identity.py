"""One deployment identity scopes the issue search, ticket records and score history."""

from tests.conformance._src_tree import calling_sites, defining_sites


def test_the_deploy_trigger_has_one_home_for_matching_a_run() -> None:
    trigger = ["teatree/smoke/smoke_trigger.py"]
    assert defining_sites("_deployment_run_pattern") == trigger
    assert calling_sites("_deployment_run_pattern") == trigger
