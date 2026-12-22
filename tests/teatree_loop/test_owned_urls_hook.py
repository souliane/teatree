from unittest.mock import patch

from django.test import SimpleTestCase

from teatree.loop.owned_urls_hook import get_owned_urls_hook
from tests._overlay_hooks import stub_overlay


class TestOwnedUrlsHook(SimpleTestCase):
    def test_the_first_overlay_with_a_hook_answers(self) -> None:
        overlays = {
            "no-hook": stub_overlay(),
            "first": stub_overlay(owned_urls=list),
            "second": stub_overlay(owned_urls=sorted),
        }

        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            hook = get_owned_urls_hook()

        assert hook is list
        assert hook(["second", "first"]) == ["second", "first"]

    def test_no_overlay_means_no_hook(self) -> None:
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={}):
            assert get_owned_urls_hook() is None

    def test_overlays_without_a_hook_leave_the_decision_to_the_caller(self) -> None:
        overlays = {
            "missing": stub_overlay(),
            "unset": stub_overlay(owned_urls=None),
        }

        with patch("teatree.core.overlay_loader.get_all_overlays", return_value=overlays):
            assert get_owned_urls_hook() is None
