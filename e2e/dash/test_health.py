"""The health page: verdict lead and the three bands."""

import pytest
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer


@pytest.mark.usefixtures("seeded_board")
def test_verdict_lead_and_the_three_bands_render(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/health/")
    expect(page.get_by_test_id("health-verdict")).to_be_visible()
    expect(page.locator("#findings")).to_contain_text("no worker runs")
    expect(page.locator("#capacity-title")).to_have_text("Capacity")
    expect(page.locator("#health-mode-title")).to_have_text("Mode")
