"""Core's dashboard layout reads `project_name` from the template context and says TeaTree when nothing provides it."""

import re
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from teatree.core.overlay_loader import get_overlay
from teatree.dash.views.base import dashboard_title


def _title(html: str) -> str:
    title = re.search(r"<title>(.*?)</title>", html)
    assert title is not None
    return title[1]


class TestTheLayoutNamesTheProjectTheContextProcessorGives(SimpleTestCase):
    def test_a_request_context_carries_the_factory_label_the_context_processor_gives(self) -> None:
        with patch.object(get_overlay().config, "brand_title", "Example"):
            html = render_to_string("dash/base.html", request=RequestFactory().get("/"))
            label = dashboard_title()

        assert _title(html) == f"{label} · Dashboard" == "Example · Dashboard"
        assert "TeaTree" not in html

    def test_a_render_with_no_request_reads_core_s_own_name(self) -> None:
        html = render_to_string("dash/base.html")

        assert _title(html) == "TeaTree · Dashboard"
