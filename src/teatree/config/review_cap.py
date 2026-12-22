"""The automatic-review daily limit's default and stored-value parser."""

import logging
from functools import lru_cache

from teatree.config.value_coercion import strict_int

REVIEW_AUTO_DAILY_CAP = 10
logger = logging.getLogger(__name__)


@lru_cache(maxsize=64)
def _warn_invalid(raw: str) -> None:
    """One warning per distinct invalid value: the setting is read at every mint."""
    logger.warning("Invalid review_auto_daily_cap %s; using default %s", raw, REVIEW_AUTO_DAILY_CAP)


def reset_invalid_cap_warnings() -> None:
    _warn_invalid.cache_clear()


def parse_review_auto_daily_cap(raw: object) -> int:
    """Accept non-negative integers, retaining the default on invalid input."""
    try:
        value = strict_int(raw, accept_numeric_str=True)
    except (TypeError, ValueError):
        value = -1
    if value >= 0:
        return value
    _warn_invalid(repr(raw))
    return REVIEW_AUTO_DAILY_CAP
