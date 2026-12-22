"""The preset editor's meta form as a user-visible round trip.

Saving a description re-renders the open card carrying the new text; the paired
absence guard is the availability-pin select, which no longer exists.
"""

import pytest
from playwright.sync_api import Locator, Page, expect
from pytest_django.live_server_helper import LiveServer

from teatree.loops.preset_seed import seed_default_presets_and_schedules

# The create-preset form carries its own `description` field labelled "new preset
# description", which `get_by_label("preset description")` matches by substring — so
# every field here is scoped to the meta form, as the loops specs scope theirs.
_META_FORM = 'form[action*="/presets/meta/"]'


_OPEN_PRESET = "present"


def _description_field(page: Page) -> Locator:
    return page.get_by_test_id("preset-description")


def _open_card(live_server: LiveServer, page: Page) -> None:
    """Open the requested card AND prove it is the one that opened.

    ``_selected_name`` falls back to the active tab, then the first tab, so a spec
    naming a preset that no longer exists still renders a card and passes while
    exercising an arbitrary one.
    """
    page.goto(f"{live_server.url}/dash/presets/?preset={_OPEN_PRESET}")
    expect(page.locator(f'{_META_FORM} input[name="preset"]')).to_have_value(_OPEN_PRESET)


@pytest.fixture
def seeded_presets(request: pytest.FixtureRequest) -> None:
    """The 5 shipped presets, committed so the ``live_server`` thread sees them."""
    request.getfixturevalue("transactional_db")
    seed_default_presets_and_schedules()


@pytest.mark.usefixtures("seeded_presets")
def test_saving_a_description_round_trips_on_the_open_card(live_server: LiveServer, page: Page) -> None:
    _open_card(live_server, page)
    page.get_by_text("Describe, rename or delete this preset").click()
    _description_field(page).fill("nine to five, hands on deck")

    page.get_by_test_id("preset-save-description").click()

    expect(_description_field(page)).to_have_value("nine to five, hands on deck")


@pytest.mark.usefixtures("seeded_presets")
def test_the_meta_form_offers_no_availability_pin(live_server: LiveServer, page: Page) -> None:
    _open_card(live_server, page)

    # The description field anchors the absence assertions to a meta form that really
    # rendered — a scoped absence alone would pass against a form that never existed.
    expect(_description_field(page)).to_have_count(1)
    expect(page.locator(f'{_META_FORM} select[name="availability_pin"]')).to_have_count(0)
    expect(page.get_by_text("pins availability")).to_have_count(0)
