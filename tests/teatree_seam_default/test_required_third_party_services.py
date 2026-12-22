"""Tests for the overlay's third-party service declaration."""

from teatree.seam_default.overlay import DefaultOverlay


class TestRequiredThirdPartyServices:
    def test_declares_no_service_until_an_instance_configures_one(self) -> None:
        assert set(DefaultOverlay().config.required_third_party_services) == set()

    def test_sentry_client_config_is_empty(self) -> None:
        config = DefaultOverlay().config

        assert config.sentry_org == ""
        assert config.sentry_url == ""
