"""A personal instance leaves alone a merge request with no push in 14 days; a company instance never asks."""

import datetime as dt
from unittest.mock import Mock

import pytest
from django.utils import timezone

from teatree.deployment_mode import MODE_SETTING
from teatree.pickup_window import IDLE, PICKUP_DAYS, PUSH_UNREADABLE, outside_pickup_window


@pytest.fixture(autouse=True)
def _personal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MODE_SETTING, "personal")


@pytest.mark.parametrize(
    ("days", "outside"),
    [(0, ""), (PICKUP_DAYS - 1, ""), (PICKUP_DAYS + 1, IDLE), (40, IDLE)],
)
def test_a_personal_instance_picks_up_only_a_merge_request_pushed_within_the_window(days: int, outside: str) -> None:
    pushed = timezone.now() - dt.timedelta(days=days)

    assert outside_pickup_window(lambda: pushed) == outside


def test_an_unreadable_push_time_is_outside_the_window_as_unread_not_idle() -> None:
    assert outside_pickup_window(lambda: None) == PUSH_UNREADABLE


def test_a_company_instance_does_not_read_the_push_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MODE_SETTING, "company")
    last_push = Mock(return_value=None)

    assert outside_pickup_window(last_push) == ""
    last_push.assert_not_called()
