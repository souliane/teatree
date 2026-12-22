"""A metered provider's lane is available only when a key for it resolves, never by reading one out."""

import os
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.provider_lane import lane_available
from teatree.config import UserSettings

OPENAI_URL = "https://api.openai.com/v1"
KEY = "synthetic-lane-key"


def _settings(url: str) -> object:
    return patch(
        "teatree.agents.provider_lane.get_effective_settings", return_value=UserSettings(openai_compatible_base_url=url)
    )


class TestAMeteredProviderHasALaneOnlyWhenItsKeyResolves(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {}, clear=False))
        for name in ("OPENAI_COMPATIBLE_API_KEY", "OPENAI_COMPATIBLE_BASE_URL", "ANTHROPIC_API_KEY"):
            os.environ.pop(name, None)

    def test_the_openai_lane_needs_its_endpoint(self) -> None:
        with _settings(""), patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": KEY}):
            assert not lane_available("openai_compatible", scope="")

    def test_the_openai_lane_needs_its_key(self) -> None:
        with _settings(OPENAI_URL):
            assert not lane_available("openai_compatible", scope="")

    def test_the_openai_lane_is_available_with_both(self) -> None:
        with _settings(OPENAI_URL), patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": KEY}):
            assert lane_available("openai_compatible", scope="")

    def test_the_api_key_providers_share_the_one_pool_of_keys(self) -> None:
        assert not lane_available("anthropic_api", scope="")

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": KEY}):
            assert lane_available("api_key", scope="")
            assert lane_available("anthropic_api", scope="")
