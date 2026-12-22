"""The usage distribution of a group of real dispatch attempts."""

import dataclasses

import pytest

from teatree.core.cost_profile.aggregate import AttemptRecord, percentile, usage_stats

_DEFAULT_RECORD = AttemptRecord(
    phase="coding",
    model="claude-opus-4-8",
    input_tokens=10,
    output_tokens=100,
    cache_read_tokens=5,
    cache_write_tokens=2,
    num_turns=3,
    cost_usd=1.0,
)


def _record(**overrides: float | str) -> AttemptRecord:
    return dataclasses.replace(_DEFAULT_RECORD, **overrides)


class TestPercentile:
    """Nearest-rank, so a small group never interpolates a value nothing measured."""

    def test_median_of_odd_sample_is_the_middle_observation(self) -> None:
        assert percentile([3.0, 1.0, 2.0], 0.5) == pytest.approx(2.0)

    def test_median_of_even_sample_takes_the_lower_of_the_two_middles(self) -> None:
        assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == pytest.approx(2.0)

    def test_p95_of_a_single_observation_is_that_observation(self) -> None:
        assert percentile([7.0], 0.95) == pytest.approx(7.0)

    def test_p95_reaches_the_tail_where_the_median_does_not(self) -> None:
        values = [float(n) for n in range(1, 11)]
        assert percentile(values, 0.5) == pytest.approx(5.0)
        assert percentile(values, 0.95) == pytest.approx(10.0)

    def test_p95_still_excludes_an_outlier_thinner_than_the_top_five_percent(self) -> None:
        assert percentile([1.0] * 19 + [1000.0], 0.95) == pytest.approx(1.0)

    def test_empty_sample_raises_rather_than_returning_zero(self) -> None:
        with pytest.raises(ValueError, match="empty"):
            percentile([], 0.5)


class TestUsageStats:
    def test_billed_input_sums_prompt_plus_both_cache_dimensions(self) -> None:
        stats = usage_stats([_record(input_tokens=10, cache_read_tokens=5, cache_write_tokens=2)])
        assert stats.median_billed_input_tokens == pytest.approx(17.0)

    def test_total_cost_sums_every_attempt_in_the_group(self) -> None:
        assert usage_stats([_record(cost_usd=1.5), _record(cost_usd=2.5)]).total_cost_usd == pytest.approx(4.0)

    def test_p95_separates_from_median_so_variance_is_visible(self) -> None:
        stats = usage_stats([_record(output_tokens=100) for _ in range(9)] + [_record(output_tokens=9_000)])
        assert stats.median_output_tokens == pytest.approx(100.0)
        assert stats.p95_output_tokens == pytest.approx(9_000.0)

    def test_attempts_counts_the_group(self) -> None:
        assert usage_stats([_record(), _record()]).attempts == 2

    def test_is_frozen(self) -> None:
        stats = usage_stats([_record()])
        with pytest.raises(AttributeError):
            stats.attempts = 99  # ty: ignore[invalid-assignment]
