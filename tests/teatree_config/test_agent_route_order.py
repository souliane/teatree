"""``agent_route_order`` lists the access routes in the order they are tried; a login is always tried first."""

import pytest
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.config.write_validation import ConfigWriteError, validate_config_write


class TestTheRouteOrderSetting(TestCase):
    def test_it_ships_the_logins_then_the_api_key(self) -> None:
        assert get_effective_settings(None).agent_route_order == ["subscription", "api_key"]


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        (["subscription", "api_key"], ["subscription", "api_key"]),
        (["subscription"], ["subscription"]),
        (["Subscription", " API_KEY "], ["subscription", "api_key"]),
    ],
)
def test_a_valid_order_is_written_in_its_canonical_form(written: list[str], stored: list[str]) -> None:
    assert validate_config_write("agent_route_order", written) == stored


@pytest.mark.parametrize(
    "refused",
    [
        ["subscription", "claude_vertex"],
        ["api_key", "subscription"],
        [],
        ["subscription", "api_key", "api_key"],
        "subscription",
    ],
)
def test_an_order_naming_vertex_or_putting_a_paid_route_ahead_of_the_logins_is_refused(refused: object) -> None:
    with pytest.raises(ConfigWriteError):
        validate_config_write("agent_route_order", refused)
