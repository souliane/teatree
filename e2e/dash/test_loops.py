"""The starved chip on the loops page.

A loop the preset admits with no timer chain behind it says it does not start until the chain
is headed.
"""

import pytest
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import LoopItem, require
from teatree.core.models.loop import Loop
from teatree.core.models.loop_preset import Mode, ModeOverride
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.registry import iter_loops
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.loops.timer_reconciler import ensure_loop_timers

#: The height a closed row may take on a phone.
CLOSED_ROW_PX = 120


@pytest.mark.usefixtures("transactional_db")
def test_the_dispatch_loop_describes_owner_questions(live_server: LiveServer, page: Page) -> None:
    seed_default_loops_and_prompts()

    page.goto(f"{live_server.url}/dash/loops/")

    dispatch_row = page.get_by_test_id("loop-row").and_(page.locator('[data-loop="dispatch"]'))
    expect(dispatch_row).to_contain_text("Gives waiting work to an agent and sends you its questions.")
    expect(page.locator("body")).not_to_contain_text("deferred", ignore_case=True, use_inner_text=True)


@pytest.fixture
def starved_loop(request: pytest.FixtureRequest) -> str:
    """A registered live-tick loop the preset forces ON, with no timer chain at all.

    Committed via ``transactional_db`` so the ``live_server`` thread serving the browser
    sees the rows. The name comes from the registry because the loops panel is
    registry-keyed — a row naming no registered mini-loop never renders.
    """
    request.getfixturevalue("transactional_db")
    name = iter_loops()[0].name
    Loop.objects.filter(name=name).delete()
    Loop.objects.create(name=name, script=f"{name}/run.py", delay_seconds=60, enabled=None, last_run_at=None)
    Mode.objects.create(name="e2e-forced-on", entries={name: True})
    ModeOverride.objects.set_override("e2e-forced-on", reason="e2e: force the loop admitted")
    return name


def test_a_starved_loop_shows_a_chip_that_clears_once_the_chain_is_headed(
    live_server: LiveServer, page: Page, starved_loop: str
) -> None:
    page.goto(f"{live_server.url}/dash/loops/")
    row = page.get_by_test_id("loop-row").and_(page.locator(f'[data-loop="{starved_loop}"]'))
    expect(row).to_contain_text("Does not start")

    ensure_loop_timers()

    page.reload()
    row = page.get_by_test_id("loop-row").and_(page.locator(f'[data-loop="{starved_loop}"]'))
    expect(row).not_to_contain_text("Does not start")


@pytest.mark.usefixtures("layout_site")
def test_on_a_phone_a_closed_row_is_short_and_shows_no_form(live_server: LiveServer, page: Page) -> None:
    page.set_viewport_size({"width": 375, "height": 812})
    page.goto(f"{live_server.url}/dash/loops/")
    heights = [
        LoopItem(page, loop.name).root.evaluate("(row) => row.getBoundingClientRect().height") for loop in iter_loops()
    ]

    require(f"a closed row is {max(heights)}px high", holds=max(heights) <= CLOSED_ROW_PX)
    expect(page.locator("#loops-table form:visible")).to_have_count(0)


@pytest.mark.usefixtures("transactional_db")
def test_a_switch_on_a_preset_changes_the_loop_there_and_on_loops(live_server: LiveServer, page: Page) -> None:
    seed_default_loops_and_prompts()
    seed_default_presets_and_schedules()
    ModeOverride.objects.set_override("present", reason="e2e: the preset under test")
    page.goto(f"{live_server.url}/dash/presets/?preset=present")
    switch = page.locator('[data-switch="news"]')

    switch.get_by_role("button", name="News: on. Switch it off").click()

    expect(switch.get_by_role("button", name="News: off. Switch it on")).to_be_visible()
    expect(switch).to_contain_text("Changed")
    page.goto(f"{live_server.url}/dash/loops/")
    expect(LoopItem(page, "news").root).to_contain_text("Off in the preset Present")
