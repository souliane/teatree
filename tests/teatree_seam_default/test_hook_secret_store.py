"""The four secret-store patches reach the mounted Secret Manager files through the overlay's hook.

With the overlay registry unreadable every operation is refused, because it cannot be told which store holds the key.
While overlays are being discovered a read finds nothing, a listing is empty and a write
or a removal is refused.
"""

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core import overlay_loader
from teatree.core.overlay_loader import get_all_overlays, reset_overlay_cache
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.secrets import SecretStoreError, pass_entry_names, read_pass, remove_pass, write_pass
from tests._factory_store_fakes import CANARY, GITLAB_SECRET, fake_venue

ENTRY = "dummy/probe/entry"
PREFIX = "dummy/probe"
DISCOVERY_ENTRY = "dummy/discovery-probe"


def _refusal(operation: Callable[[], object]) -> bool:
    try:
        operation()
    except SecretStoreError:
        return True
    return False


class DiscoveryTouchesTheStore(DefaultOverlay):
    def __init__(self) -> None:
        self.read_during_discovery = read_pass(DISCOVERY_ENTRY)
        self.refused_during_discovery = [
            _refusal(lambda: write_pass(DISCOVERY_ENTRY, CANARY)),
            _refusal(lambda: remove_pass(DISCOVERY_ENTRY)),
        ]
        self.listed_during_discovery = pass_entry_names(PREFIX)
        super().__init__()


@pytest.mark.real_secret_store
class TestTheHookRoutesTheFourOperationsToTheMount(TestCase):
    def test_a_mounted_entry_is_read_a_write_and_a_removal_are_refused_and_nothing_reaches_pass(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(GITLAB_SECRET, CANARY)

            assert read_pass("gitlab/pat") == CANARY
            assert read_pass(ENTRY) == ""
            assert pass_entry_names(PREFIX) == frozenset()
            assert _refusal(lambda: write_pass(ENTRY, CANARY))
            assert _refusal(lambda: remove_pass("gitlab/pat"))
            assert read_pass("gitlab/pat") == CANARY

            assert venue.pass_calls == []


@pytest.mark.real_secret_store
class TestOverlayDiscoveryTouchingTheStoreDoesNotRecurse(TestCase):
    def setUp(self) -> None:
        probe = SimpleNamespace(name="t3-probe", value="probe:Overlay", load=lambda: DiscoveryTouchesTheStore)
        self.enterContext(patch.object(overlay_loader, "overlay_entry_points", return_value=(probe,)))
        reset_overlay_cache()
        self.addCleanup(reset_overlay_cache)

    def test_a_read_finds_nothing_a_listing_is_empty_and_a_write_and_a_removal_are_refused_while_discovering(
        self,
    ) -> None:
        with fake_venue() as venue:
            discovered = get_all_overlays()["t3-probe"]

            assert discovered.read_during_discovery == ""
            assert discovered.refused_during_discovery == [True, True]
            assert discovered.listed_during_discovery == frozenset()
            assert venue.pass_calls == []

    def test_once_discovered_a_mounted_entry_is_served_by_the_mount(self) -> None:
        with fake_venue() as venue:
            get_all_overlays()
            venue.mount_file(GITLAB_SECRET, CANARY)
            calls_before = venue.pass_calls

            assert read_pass("gitlab/pat") == CANARY
            assert venue.pass_calls == calls_before


@pytest.mark.real_secret_store
class TestAnUnreadableOverlayRegistry(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken"))
        )

    def test_every_operation_is_refused_and_none_reaches_pass(self) -> None:
        with fake_venue() as venue:
            for operation in (
                lambda: write_pass(ENTRY, CANARY),
                lambda: remove_pass(ENTRY),
                lambda: read_pass(ENTRY),
                lambda: pass_entry_names(PREFIX),
            ):
                with pytest.raises(SecretStoreError, match="overlay registry is unreadable"):
                    operation()

            assert venue.pass_calls == []
