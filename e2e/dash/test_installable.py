"""The dashboard installs as a web app on a phone: Chromium itself reports no installability error.

``Page.getInstallabilityErrors`` is the check Chromium runs before it offers "Install app": a missing or unreadable
manifest, a start URL outside its scope, a display mode with no app window or an icon too small for a launcher each
come back as an error. Only the full Chromium build in a profile of its own answers it; the headless shell and an
incognito context report nothing or ``in-incognito``, so the spec launches that build itself.
"""

import os
from pathlib import Path

import pytest
from playwright.sync_api import Playwright
from pytest_django.live_server_helper import LiveServer

from e2e.dash.browser_launch import BROWSER_EXECUTABLE_ENV, browser_launch_overrides
from e2e.dash.pom import require

_INSTALL_FROM = ("/dash/board/", "/login/")
_MANIFEST_URL = "/static/dash/manifest.json"


@pytest.mark.usefixtures("seeded_board")
@pytest.mark.parametrize("path", _INSTALL_FROM)
def test_chromium_finds_nothing_that_stops_the_install(
    live_server: LiveServer, playwright: Playwright, tmp_path: Path, path: str
) -> None:
    launch = browser_launch_overrides(os.environ.get(BROWSER_EXECUTABLE_ENV)) or {"channel": "chromium"}
    context = playwright.chromium.launch_persistent_context(tmp_path / "profile", headless=True, **launch)
    try:
        page = context.new_page()
        page.goto(f"{live_server.url}{path}")
        page.wait_for_load_state("networkidle")
        cdp = context.new_cdp_session(page)
        manifest = cdp.send("Page.getAppManifest")
        errors = cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
    finally:
        context.close()

    found = (manifest["url"].removeprefix(live_server.url), manifest["errors"], errors)
    require(f"Chromium would install the app from {path}: {found}", holds=found == (_MANIFEST_URL, [], []))
