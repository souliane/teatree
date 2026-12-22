import logging

from django.test import TestCase

from teatree.config import UserSettings, effective_independent_reviewer_identities, get_effective_settings
from teatree.config.derived_fields import registered_reviewer_handles
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.derived_fields_provider import build_and_register
from tests._overlay_hooks import stub_overlay
from tests._owner_aliases import register_owner_aliases


class TestReviewerHandlesAreRegistered(TestCase):
    def setUp(self) -> None:
        self.addCleanup(build_and_register, get_overlay)

    def test_an_overlay_listing_no_reviewer_admits_the_operators_it_derives(self) -> None:
        register_owner_aliases("the-owner")

        assert effective_independent_reviewer_identities(get_effective_settings()) == {"the-owner"}

    def test_the_overlays_reviewers_join_the_owners_aliases_canonicalised_and_without_blanks(self) -> None:
        build_and_register(lambda _name: stub_overlay(independent_reviewer_handles=lambda: ["A-Second-Admin", " "]))

        admitted = effective_independent_reviewer_identities(UserSettings(user_identity_aliases=["The-Owner"]))

        assert admitted == {"the-owner", "a-second-admin"}

    def test_an_unreadable_overlay_lists_no_reviewer_and_says_so(self) -> None:
        def unreadable(_name: str | None) -> OverlayBase:
            raise RuntimeError("control db unreachable")

        build_and_register(unreadable)

        with self.assertLogs("teatree.core.overlays.derived_fields_provider", level=logging.WARNING):
            assert registered_reviewer_handles("any-overlay") == []
