"""One scheduled-eval path determines whether outstanding findings have recovered."""

from tests.conformance._src_tree import calling_sites, defining_sites


def test_scheduled_evals_share_one_recovery_check() -> None:
    assert defining_sites("_eval_coverage_recovered") == ["teatree/agents/evals_phase.py"]
    assert calling_sites("_eval_coverage_recovered") == ["teatree/agents/evals_phase.py"]
