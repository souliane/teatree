import pytest

from teatree.core.admission.write_ceiling import BudgetCapacity


@pytest.mark.parametrize(("count", "pace", "expected"), [(100, 0.29, 29), (4, 0.05, 1), (0, 0.29, 0)])
def test_budget_rounding_preserves_the_measured_bound(count: int, pace: float, expected: int) -> None:
    assert BudgetCapacity(physical=count, pace=pace).value == expected
