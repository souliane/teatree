"""``warn_throttled`` surfaces a persistent fault once per window, then quiets to debug."""

import logging
import math

import pytest

from teatree.utils import throttled_log
from teatree.utils.throttled_log import digitless, info_throttled, reset_throttle, warn_throttled

_logger = logging.getLogger("teatree.tests.throttled")


@pytest.fixture(autouse=True)
def _clean_throttle_state() -> None:
    reset_throttle()


def test_first_occurrence_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        warn_throttled(_logger, "probe", "health read failed")
    records = [r for r in caplog.records if r.name == _logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert "health read failed" in records[0].getMessage()


def test_recurrence_within_window_drops_to_debug(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        warn_throttled(_logger, "probe", "health read failed", window_seconds=3600)
        warn_throttled(_logger, "probe", "health read failed", window_seconds=3600)
        warn_throttled(_logger, "probe", "health read failed", window_seconds=3600)
    levels = [r.levelno for r in caplog.records if r.name == _logger.name]
    # First surfaces at warning; the persistent recurrences stay at debug so a
    # per-tick fault does not spam the log every beat.
    assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]


def test_distinct_keys_each_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        warn_throttled(_logger, "collector-a", "a failed", window_seconds=3600)
        warn_throttled(_logger, "collector-b", "b failed", window_seconds=3600)
    levels = [r.levelno for r in caplog.records if r.name == _logger.name]
    assert levels == [logging.WARNING, logging.WARNING]


def test_expired_window_warns_again(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        # window_seconds=0 means the throttle window has always elapsed, so every
        # call is treated as a fresh occurrence and re-warns.
        warn_throttled(_logger, "probe", "health read failed", window_seconds=0)
        warn_throttled(_logger, "probe", "health read failed", window_seconds=0)
    levels = [r.levelno for r in caplog.records if r.name == _logger.name]
    assert levels == [logging.WARNING, logging.WARNING]


def test_info_throttled_logs_info_once_then_debug(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        info_throttled(_logger, "walk", "withheld", window_seconds=3600)
        info_throttled(_logger, "walk", "withheld", window_seconds=3600)
    assert [r.levelno for r in caplog.records if r.name == _logger.name] == [logging.INFO, logging.DEBUG]


def test_digitless_collapses_every_digit_run() -> None:
    assert digitless("occupancy 16 at/over bound 17; task 204") == "occupancy N at/over bound N; task N"


def test_a_key_per_item_stops_growing_the_store_and_only_the_oldest_key_speaks_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    keys = [f"own-mr-take:{number}" for number in range(10_000)]
    for key in keys:
        info_throttled(_logger, key, "untaken", window_seconds=math.inf)

    with caplog.at_level(logging.DEBUG, logger=_logger.name):
        info_throttled(_logger, keys[-1], "untaken", window_seconds=math.inf)
        info_throttled(_logger, keys[0], "untaken", window_seconds=math.inf)

    assert [r.levelno for r in caplog.records if r.name == _logger.name] == [logging.DEBUG, logging.INFO]
    assert len(throttled_log._last_warned) < len(keys)
