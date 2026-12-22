"""The settings page: sections on the left, one section's rows on the right.

The browser-level counterpart to ``tests/teatree_dash/views/test_settings.py`` — it proves
what the test client cannot: that the nav really lost its Config entry, that a bookmark on
the old URL lands here, that a secret's value is absent from what the browser received, and
that selecting a section swaps ONLY the detail pane while the rest of the document stands.

Every heading locator is ``exact=True``. Playwright matches an accessible name by
case-insensitive SUBSTRING by default, and this page legitimately carries both a
``Credentials`` readout and a ``Kill switches & credentials`` settings section — two
different questions about the same coordinates. A substring locator cannot tell them
apart and resolves to two elements; the exact one names which panel is meant.
"""

import re

import pytest
from django.urls import reverse
from playwright.sync_api import Locator, Page, expect
from pytest_django.live_server_helper import LiveServer

from teatree.core.models.config_setting import ConfigSetting
from teatree.dash.settings_editor import SettingsSection, build_settings_sections

#: The section a browser assertion navigates to — a leaf several levels down, so the pane
#: swap is exercised against real nesting rather than a top-level group.
_REVIEW = ("Gates", "Quality", "Review")

#: The viewport the before-measurements were taken in, and the height ceiling this change
#: has to stay under. Before: 1,925px wide inside 1,600px, and 14,212px tall.
_VIEWPORT = {"width": 1600, "height": 1000}
_MAX_PAGE_HEIGHT_PX = 4000


def _section(path: tuple[str, ...]) -> SettingsSection:
    return next(section for section in build_settings_sections() if section.path == path)


def _nav(page: Page) -> Locator:
    return page.locator('nav.ac-md-list[aria-label="Settings sections"]')


def _nav_link(page: Page, section: SettingsSection) -> Locator:
    return _nav(page).locator(f'a[href="?section={section.slug}"]')


def _rows(page: Page) -> Locator:
    return page.get_by_test_id("setting-row")


def _row(page: Page, key: str) -> Locator:
    return _rows(page).and_(page.locator(f"#setting-{key}"))


def _value(page: Page, key: str) -> Locator:
    return _row(page, key).get_by_test_id("setting-value")


@pytest.mark.usefixtures("seeded_board")
def test_the_nav_lists_every_section_and_the_pane_shows_one(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/settings/")
    expect(_nav(page)).to_be_visible()
    expect(_nav(page).locator("a[data-ui-place]")).to_have_count(len(build_settings_sections()))
    first = build_settings_sections()[0]
    expect(_rows(page)).to_have_count(first.key_count)


@pytest.mark.usefixtures("seeded_board")
def test_selecting_a_section_swaps_only_the_detail_pane(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/settings/")
    section = _section(_REVIEW)
    page.evaluate("() => { window.__documentKept = true; }")
    _nav_link(page, section).click()
    pane = page.locator("#settings-pane")
    expect(pane.locator(f'[data-group-slug="{section.slug}"]')).to_be_visible()
    expect(_rows(page)).to_have_count(section.key_count)
    expect(_nav_link(page, section)).to_have_attribute("aria-current", "page")
    expect(page.locator("#credentials > summary")).to_contain_text("Logins and keys")
    page.wait_for_function("() => window.__documentKept === true")


@pytest.mark.usefixtures("seeded_board")
def test_every_section_is_reachable_and_renders_its_own_rows(live_server: LiveServer, page: Page) -> None:
    # The never-drop guarantee at browser level: each section opens a pane carrying exactly
    # the keys the nav counted for it.
    for section in build_settings_sections():
        page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
        expect(page.locator(f'[data-group-slug="{section.slug}"]')).to_be_visible()
        expect(_rows(page)).to_have_count(section.key_count)


@pytest.mark.usefixtures("seeded_board")
def test_a_click_to_edit_persists_with_no_save_button(live_server: LiveServer, page: Page) -> None:
    # `agent_harness_provider` is an enum, so its cell is a select and picking an option IS the write.
    # There is no Save anywhere on the page — that is the whole point of editing in place.
    section = _section(("Agents", "Mode & harness"))
    page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
    expect(page.locator('#settings-pane button[type="submit"]')).to_have_count(0)
    _value(page, "agent_harness_provider").select_option('"api_key"')
    verdict = _row(page, "agent_harness_provider").get_by_test_id("setting-verdict")
    expect(verdict).to_contain_text("Changed")
    expect(verdict).to_have_attribute("title", re.compile(r"DB global scope"))
    page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
    expect(_value(page, "agent_harness_provider")).to_have_value('"api_key"')
    expect(_rows(page)).to_have_count(section.key_count)


@pytest.mark.usefixtures("seeded_board")
def test_a_refused_edit_says_why_and_leaves_no_stale_text_looking_saved(live_server: LiveServer, page: Page) -> None:
    # `provision_max_concurrency` is an int, so its cell is free text and a non-JSON value reaches the
    # validator. The refusal has to be VISIBLE in the row, and the cell has to come back
    # holding what is actually stored rather than the text that failed.
    section = _section(("Infrastructure", "Provisioning"))
    page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
    cell = _value(page, "provision_max_concurrency")
    cell.fill("not-json")
    cell.blur()
    expect(_row(page, "provision_max_concurrency")).to_contain_text("invalid JSON value")
    expect(_value(page, "provision_max_concurrency")).not_to_have_value("not-json")


@pytest.mark.usefixtures("seeded_board")
def test_one_row_has_one_value_column_and_the_nav_counts_what_drifted(live_server: LiveServer, page: Page) -> None:
    ConfigSetting.objects.set_value("provision_max_concurrency", 4)
    ConfigSetting.objects.create(scope="demo-overlay", key="provision_max_concurrency", value=7)
    section = _section(("Infrastructure", "Provisioning"))
    page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
    # ONE row and ONE value column, however many scopes hold a row for it.
    expect(_row(page, "provision_max_concurrency")).to_have_count(1)
    expect(_row(page, "provision_max_concurrency")).to_contain_text("TeaTree ships")
    expect(_nav_link(page, section).locator(".ac-md-note")).to_contain_text("· 1 changed")


@pytest.mark.usefixtures("seeded_board")
def test_the_page_carries_no_form_fields_of_its_own(live_server: LiveServer, page: Page) -> None:
    # Every write here is an htmx POST riding the body's hx-headers; the one real form is the top bar's sign-out.
    page.goto(f"{live_server.url}/dash/settings/")
    expect(page.locator('main input[name="csrfmiddlewaretoken"]')).to_have_count(0)
    expect(page.locator('#settings-pane input[type="hidden"]')).to_have_count(0)


@pytest.mark.usefixtures("seeded_board")
def test_the_page_fits_the_viewport_and_is_a_fraction_of_its_old_height(live_server: LiveServer, page: Page) -> None:
    # A failing wait_for_function raises with the live measurement, so the two conditions
    # read as assertions without reaching for `assert` (banned in this lane).
    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{live_server.url}/dash/settings/")
    page.wait_for_function(f"() => document.documentElement.scrollWidth <= {_VIEWPORT['width']}")
    page.wait_for_function(f"() => document.documentElement.scrollHeight < {_MAX_PAGE_HEIGHT_PX}")


@pytest.mark.usefixtures("seeded_board")
def test_the_page_absorbs_the_retired_config_readouts(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/settings/")
    expect(page.locator("#model-pins > summary")).to_have_text("Models the agents use")
    expect(page.locator("#credentials > summary")).to_contain_text("Logins and keys")
    expect(page.locator("#self-repairs > summary")).to_have_text("Settings TeaTree corrected itself")


@pytest.mark.usefixtures("seeded_board")
def test_the_old_config_url_lands_on_the_settings_page_with_no_config_nav_entry(
    live_server: LiveServer, page: Page
) -> None:
    page.goto(f"{live_server.url}/dash/config/")
    expect(page).to_have_url(f"{live_server.url}/dash/settings/")
    places = page.locator("nav.ac-nav a")
    expect(places.filter(has_text=re.compile(r"^Config$"))).to_have_count(0)
    expect(page.locator(f'nav.dash-places a[href="{reverse("dash:settings")}"]')).to_have_attribute(
        "aria-current", "page"
    )


@pytest.mark.usefixtures("seeded_board")
def test_a_configured_secret_never_reaches_the_browser(live_server: LiveServer, page: Page) -> None:
    ConfigSetting.objects.set_value(
        "operator_oauth_apps",
        {
            "gitlab": {
                "client_id": "sentinel-marker-xyz",
                "client_secret_pass_key": "gitlab/operator-oauth-client-secret",
                "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
            }
        },
    )
    section = _section(("Registries", "Agent tables & cold reads"))
    page.goto(f"{live_server.url}/dash/settings/?section={section.slug}")
    expect(_row(page, "operator_oauth_apps")).to_contain_text("***")
    expect(page.locator("body")).not_to_contain_text("sentinel-marker-xyz")
