"""``reask_group_mention`` is the overlay's review group or nothing, never a person."""

from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from teatree.loop.scanners.review_nag_mention import reask_group_mention
from tests.teatree_loop.test_review_nag_scanner import FakeSlack

_TARGET = "teatree.loop.scanners.review_nag_mention.get_overlay"


class TestReaskGroupMention(SimpleTestCase):
    def test_the_overlays_group_mention_is_the_mention(self) -> None:
        overlay = SimpleNamespace(review_group_mention=lambda _messaging, channel_id: f"<!subteam^S0{channel_id}>")
        with patch(_TARGET, return_value=overlay):
            assert reask_group_mention(FakeSlack(), overlay_name="t3-acme", channel_id="C1") == "<!subteam^S0C1>"

    def test_an_overlay_naming_no_group_names_nobody(self) -> None:
        with patch(_TARGET, return_value=SimpleNamespace(review_group_mention=None)):
            assert reask_group_mention(FakeSlack(), overlay_name="t3-acme", channel_id="C1") == ""

    def test_an_unresolvable_overlay_names_nobody(self) -> None:
        with patch(_TARGET, side_effect=ImproperlyConfigured("no overlay")):
            assert reask_group_mention(FakeSlack(), overlay_name="", channel_id="C1") == ""
