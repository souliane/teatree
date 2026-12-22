"""The dashboard names itself once: the header and the browser title are one name, declared by the overlay."""

from django.test import RequestFactory, TestCase

from teatree.dash.views.base import dashboard_title
from teatree.ops.context_processors import project_name
from teatree.seam_default import overlay_settings


class TestTheDashboardNamesItselfOnce(TestCase):
    def test_the_overlay_declares_the_name(self) -> None:
        assert dashboard_title() == overlay_settings.BRAND_TITLE == "TeaTree"

    def test_the_header_and_the_browser_title_read_the_same_value(self) -> None:
        assert project_name(RequestFactory().get("/dash/")) == {"project_name": "TeaTree"}
