"""Modules below ``teatree.core`` read the registered overlays through one seam, not by importing the loader."""

from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.utils.overlay_hooks import OptionalHooks
from teatree.utils.overlay_reader import _OverlayReaderSlot, all_overlays
from tests._overlay_hooks import stub_overlay


class TestTheSeamTheLoaderRegisters:
    def test_it_answers_what_the_loader_reads_now_so_a_patched_loader_is_still_seen(self) -> None:
        overlays = {"acme": stub_overlay(owned_urls=list)}

        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert all_overlays() == overlays


class TestWithNoReaderRegistered:
    def test_the_registry_is_unreadable_rather_than_empty(self) -> None:
        with patch("teatree.utils.overlay_reader.ensure_django") as bootstrap, pytest.raises(ImproperlyConfigured):
            _OverlayReaderSlot().all_overlays()

        bootstrap.assert_called_once_with()

    def test_the_bootstrap_it_triggers_can_register_the_reader(self) -> None:
        slot = _OverlayReaderSlot()
        overlays = {"acme": OptionalHooks()}

        with patch("teatree.utils.overlay_reader.ensure_django", side_effect=lambda: slot.register(lambda: overlays)):
            assert slot.all_overlays() == overlays
