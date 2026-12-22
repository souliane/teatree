"""A memory stall that is rising while pages move is peril only once it is a real stall, not a fraction of a percent."""

import pytest

from teatree.core.admission.measured_admission import PERIL, Metric, Sample, _pressure_verdict


def _sample(*, full: float, middle: float, long: float, name: str = "memory.full") -> Sample:
    def metric(value: float) -> Metric:
        return Metric(value=value, source="/proc/pressure/memory", at=1.0, scope="host")

    return Sample(
        at=1.0,
        metrics={name: metric(full), f"{name}.avg60": metric(middle), f"{name}.avg300": metric(long)},
    )


@pytest.mark.parametrize("name", ["memory.full", "cgroup.memory.full"])
class TestAMemoryStallWithPagesMoving:
    def test_a_rising_tenth_of_a_percent_with_one_swap_page_is_not_peril(self, name: str) -> None:
        current = _sample(full=0.11, middle=0.05, long=0.0, name=name)

        _line, verdict = _pressure_verdict(name, current, paging=True)

        assert verdict != PERIL

    @pytest.mark.parametrize("value", [2.0, 3.5, 40.0])
    def test_a_rising_stall_of_two_percent_or_more_with_paging_is_peril(self, name: str, value: float) -> None:
        current = _sample(full=value, middle=value / 2, long=value / 4, name=name)

        assert _pressure_verdict(name, current, paging=True)[1] == PERIL

    def test_a_stall_at_the_limit_is_peril_whatever_the_trend(self, name: str) -> None:
        current = _sample(full=100.0, middle=100.0, long=100.0, name=name)

        assert _pressure_verdict(name, current, paging=False)[1] == PERIL

    def test_a_rising_stall_without_paging_still_only_stops_growth(self, name: str) -> None:
        current = _sample(full=3.0, middle=2.0, long=1.0, name=name)

        assert _pressure_verdict(name, current, paging=False)[1] != PERIL
