"""The identifiers core may not name are the default overlay's own declarations, at their generic values."""

from django.test import SimpleTestCase

from teatree.core.overlay_loader import get_overlay
from teatree.core.review.mr_title import get_overlay_publish_gates

_FACTORY = "t3-teatree"
_DEFAULT = "t3-teatree"


class TestTheDefaultOverlayDeclaresItsIdentifiers(SimpleTestCase):
    def test_no_namespace_loses_its_closing_trailers_by_default(self) -> None:
        assert get_overlay_publish_gates(_FACTORY) == []

    def test_the_full_fleet_scanners_and_the_dogfood_smoke_name_the_default_overlay(self) -> None:
        config = get_overlay(_FACTORY).config

        assert config.scanned_overlays == [_DEFAULT]
        assert config.dogfood_smoke_target == _DEFAULT
