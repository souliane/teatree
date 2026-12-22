"""Durations as a person reads them."""

import pytest

from teatree.utils.humanize import humanize_duration


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(45, "45s"), (150, "2m 30s"), (120, "2m"), (3900, "1h 5m"), (3600, "1h"), (0, "0s"), (-5, "0s")],
)
def test_a_duration_is_written_in_its_two_largest_units(seconds: int, text: str) -> None:
    assert humanize_duration(seconds) == text
