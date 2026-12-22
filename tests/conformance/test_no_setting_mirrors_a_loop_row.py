"""A loop's cadence lives on its own row and its skill in code, so no setting may carry a second copy of either."""

import re
from collections.abc import Iterable

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS

_LOOP_COPY = re.compile(r".*(_cadence(_[a-z]+)?|_daily_at|_delay_seconds|_skill)")
#: Reviewer dispatch reads it for every review task, not only the review loop's.
_READ_OUTSIDE_A_LOOP = frozenset({"review_skill"})
RETIRED_LOOP_COPIES = (
    "architectural_review_cadence_hours",
    "architectural_review_skill",
    "backlog_sweep_skill",
    "docs_refresh_skill",
    "dogfood_smoke_skill",
    "pull_main_clone_cadence_hours",
    "scanning_news_cadence_hours",
    "scanning_news_skill",
)


def _loop_copies(keys: Iterable[str]) -> list[str]:
    return sorted(key for key in keys if _LOOP_COPY.fullmatch(key) and key not in _READ_OUTSIDE_A_LOOP)


def test_no_declared_setting_copies_a_loop_cadence_or_skill() -> None:
    assert "review_skill" in ALL_KNOWN_CONFIG_SETTINGS
    assert _loop_copies(ALL_KNOWN_CONFIG_SETTINGS) == []


def test_every_retired_loop_copy_would_be_found_again() -> None:
    assert _loop_copies(RETIRED_LOOP_COPIES) == sorted(RETIRED_LOOP_COPIES)
