"""The theme toggle pins light or dark and persists it; with no pin a load follows the OS scheme.

The header toggle is ac-ui's: it cycles auto, then the scheme the OS does not use, then the other one,
and stores the choice under Django admin's own ``theme`` key, so /admin/ follows it too.
"""

from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import BoardPage

_DARK_CANVAS = "rgb(16, 20, 15)"
_LIGHT_CANVAS = "rgb(246, 247, 244)"


def test_toggle_pins_a_theme_and_the_pin_survives_a_reload(live_server: LiveServer, page: Page) -> None:
    page.emulate_media(color_scheme="dark")
    BoardPage(page, live_server.url).open()
    html = page.locator("html")
    toggle = page.locator("[data-ui-theme-toggle]")

    toggle.click()
    expect(html).to_have_attribute("data-theme", "light")
    expect(page.locator("body")).to_have_css("background-color", _LIGHT_CANVAS)
    toggle.click()
    expect(html).to_have_attribute("data-theme", "dark")

    page.reload()
    expect(html).to_have_attribute("data-theme", "dark")
    expect(page.locator("body")).to_have_css("background-color", _DARK_CANVAS)


def test_the_pin_is_stored_under_django_admins_theme_key(live_server: LiveServer, page: Page) -> None:
    page.emulate_media(color_scheme="dark")
    BoardPage(page, live_server.url).open()
    page.locator("[data-ui-theme-toggle]").click()

    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    stored = page.evaluate("() => localStorage.getItem('theme')")
    if stored != "light":
        msg = f"the theme is stored as {stored!r}, not under Django admin's 'theme' key as 'light'"
        raise AssertionError(msg)


def test_first_load_respects_prefers_color_scheme(live_server: LiveServer, page: Page) -> None:
    page.emulate_media(color_scheme="dark")
    page.goto(f"{live_server.url}/dash/board/")
    expect(page.locator("body")).to_have_css("background-color", _DARK_CANVAS)

    page.emulate_media(color_scheme="light")
    page.reload()
    expect(page.locator("body")).to_have_css("background-color", _LIGHT_CANVAS)
