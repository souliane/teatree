"""The dashboard names itself by its overlay's brand, "Example" here."""

import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from teatree.core.overlay_loader import get_overlay
from teatree.dash.views.base import NAV_PLACES

_BRAND = re.compile(r'<a class="ac-brand" href="/">(?P<brand>.*?)</a>', re.DOTALL)


class DashboardBrandTestCase(TestCase):
    def setUp(self) -> None:
        self.client.force_login(get_user_model().objects.create_user("operator", is_staff=True))
        self.enterContext(patch.object(get_overlay().config, "brand_title", "Example"))

    def test_the_header_reads_the_brand(self) -> None:
        body = self.client.get(reverse("dash:board")).content.decode()

        brand = _BRAND.search(body)
        assert brand is not None
        assert re.sub(r"<[^>]+>", " ", brand["brand"]).strip() == "Example"

    def test_the_nav_is_one_labelled_landmark_holding_every_place(self) -> None:
        body = self.client.get(reverse("dash:board")).content.decode()

        nav = body.split('<nav class="ac-nav ac-nav-docked" aria-label="Main"', 1)[1].split("</nav>", 1)[0]
        assert nav.count("<a href=") == len(NAV_PLACES)

    def test_the_page_title_starts_with_factory(self) -> None:
        body = self.client.get(reverse("dash:board")).content.decode()

        title = re.search(r"<title>(.*?)</title>", body)
        assert title is not None
        assert title[1] == "Example · Pull requests"
