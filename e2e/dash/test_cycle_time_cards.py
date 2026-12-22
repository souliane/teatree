"""Each merged pull request is a readable card: labels keep their width beside a long scorecard line.

Only a browser lays out the card's label/value pairs, so the widths, the section's sideways
scroll and the theme background are measured here; the markup itself is pinned by the Django render tests.
"""

import pytest
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import CycleTimePage
from e2e.dash.seed import seed_merge_cards

_SURFACE = {"light": "rgb(255, 255, 255)", "dark": "rgb(23, 28, 21)"}


@pytest.fixture
def seeded_merge_cards(request: pytest.FixtureRequest) -> None:
    request.getfixturevalue("transactional_db")
    seed_merge_cards()


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (390, 844)])
@pytest.mark.usefixtures("seeded_merge_cards")
def test_every_label_stays_on_one_line_and_neither_the_section_nor_the_page_scrolls_sideways(
    live_server: LiveServer, page: Page, width: int, height: int
) -> None:
    page.set_viewport_size({"width": width, "height": height})
    cycle_time = CycleTimePage(page, live_server.url)
    cycle_time.open()

    expect(cycle_time.merge_cards).to_have_count(2)
    cycle_time.raise_if_labels_squeezed()
    cycle_time.raise_if_merge_section_scrolls_sideways()
    cycle_time.raise_if_page_scrolls_sideways()


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
@pytest.mark.usefixtures("seeded_merge_cards")
def test_the_merges_are_drawn_on_the_themes_surface(live_server: LiveServer, page: Page, color_scheme: str) -> None:
    page.emulate_media(color_scheme=color_scheme)
    cycle_time = CycleTimePage(page, live_server.url)
    cycle_time.open()

    expect(cycle_time.merge_list).to_have_css("background-color", _SURFACE[color_scheme])
