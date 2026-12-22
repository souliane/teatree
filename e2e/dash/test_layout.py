"""The layout audit: every dashboard page at a phone and a laptop width, seeded with the longest labels.

It fails on sideways page scroll, on a box wider than its own box (a scroll container itself may be wide), and on
text drawn over text. The control tests prove each detector fires on an injected defect, so a green run means the
page held, not that the audit looked away.
"""

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from django.utils.text import slugify
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.layout_audit import LayoutAudit
from e2e.dash.pom import require
from e2e.dash.seed import LONG_TITLE, UNBROKEN
from teatree.core.models.known_issue import KnownIssue
from teatree.dash.views.base import NAV_PLACES
from tests.teatree_dash.live_worker import a_worker_runs

PHONE = {"width": 375, "height": 812}
LAPTOP = {"width": 1440, "height": 900}
VIEWPORTS = {"phone": PHONE, "laptop": LAPTOP}
PAGES = {
    "Board": "/dash/board/",
    "Board lifecycle": "/dash/board/lifecycle/",
    "Live": "/dash/live/",
    "Health": "/dash/health/",
    "Loops": "/dash/loops/",
    "Schedule": "/dash/presets/",
    "Settings": "/dash/settings/",
    "Behaviour settings": "/dash/settings/?view=basic",
    "Skills": "/dash/skills/",
    "Sessions": "/dash/sessions/",
    "Requests": "/dash/requests/",
    "Inbox": "/dash/inbox/",
    "Cycle time": "/dash/cycle-time/",
    "Import/export": "/dash/import-export/",
    "My secrets": "/dash/me/secrets/",
}
POLLED = re.compile(r"/dash/(board/prs|board/columns|live/body|health/bands|loops/table|settings/readouts)/")


def open_page(page: Page, live_server: LiveServer, path: str, viewport: dict[str, int]) -> None:
    page.route(POLLED, lambda route: route.abort())
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size(viewport)
    answer = page.goto(f"{live_server.url}{path}")
    require(f"{path} is not served, so there is nothing to measure", holds=answer is not None and answer.ok)


@pytest.mark.usefixtures("layout_site")
@pytest.mark.parametrize("name", list(PAGES))
def test_the_page_holds_its_layout_at_a_phone_and_a_laptop_width(
    live_server: LiveServer, page: Page, picture: Callable[[str], Path], name: str
) -> None:
    broken = []
    for width_name, viewport in VIEWPORTS.items():
        open_page(page, live_server, PAGES[name], viewport)
        for theme in ("light", "dark"):
            page.emulate_media(color_scheme=theme)
            picture(f"{slugify(name)}-{width_name}-{theme}")
        try:
            LayoutAudit(page).raise_if_broken(f"{name} at {width_name}")
        except AssertionError as error:
            broken.append(str(error))
    require("\n".join(broken), holds=not broken)


@pytest.mark.usefixtures("layout_site")
@pytest.mark.parametrize("width_name", list(VIEWPORTS))
def test_the_ticket_drawer_holds_its_layout(live_server: LiveServer, page: Page, width_name: str) -> None:
    open_page(page, live_server, PAGES["Board lifecycle"], VIEWPORTS[width_name])
    page.locator('[data-object="ticket"][data-variant="card"] h3').first.click()
    expect(page.locator('#drawer [data-variant="detail"]')).to_be_visible()
    page.get_by_test_id("lifecycle-diagram").locator("summary").first.click()
    expect(page.locator("#drawer [data-ui-diagram] svg")).to_be_visible()

    LayoutAudit(page, "#drawer").raise_if_broken(f"the ticket drawer at {width_name}")


@pytest.mark.usefixtures("layout_site")
@pytest.mark.parametrize("name", list(PAGES))
def test_at_a_laptop_width_the_content_keeps_gutters_and_a_readable_measure(
    live_server: LiveServer, page: Page, name: str
) -> None:
    open_page(page, live_server, PAGES[name], LAPTOP)

    LayoutAudit(page).raise_if_the_gutters_are_narrow(name)
    LayoutAudit(page).raise_if_a_paragraph_passes_the_measure(name)


@pytest.mark.usefixtures("layout_site")
@pytest.mark.parametrize("width_name", list(VIEWPORTS))
def test_the_nav_keeps_every_place_and_marks_the_open_one(live_server: LiveServer, page: Page, width_name: str) -> None:
    open_page(page, live_server, PAGES["Loops"], VIEWPORTS[width_name])
    nav = page.get_by_role("navigation", name="Main")

    pages = page.get_by_role("navigation", name="More pages")

    expect(nav.get_by_role("link", name="More")).to_have_attribute("aria-current", "page")
    expect(pages.get_by_role("link", name="Loops")).to_have_attribute("aria-current", "page")
    require("the nav lost a place", holds=nav.get_by_role("link").count() == len(NAV_PLACES))
    require(
        "a page has no link beside its neighbours", holds=pages.get_by_role("link").count() == len(NAV_PLACES[-1][1])
    )


@pytest.mark.usefixtures("layout_site")
def test_at_a_phone_width_a_data_list_row_is_a_stacked_card_labelled_by_column(
    live_server: LiveServer, page: Page
) -> None:
    open_page(page, live_server, PAGES["Loops"], PHONE)
    jobs = page.locator("#infra-slots")
    jobs.locator("summary").click()
    row = jobs.locator('[data-component="table"] tbody tr').first
    cells = row.locator("td[data-label]:not(.ac-primary)")
    labels = [cells.nth(index).get_attribute("data-label") for index in range(cells.count())]
    shown = [
        cells.nth(index).evaluate("(td) => getComputedStyle(td, '::before').content") for index in range(cells.count())
    ]

    expect(row).to_have_css("display", "block")
    require("a job row has no labelled cell", holds=bool(labels))
    require(f"cells show {shown}, labelled {labels}", holds=shown == [f'"{label}"' for label in labels])


@pytest.mark.usefixtures("layout_site")
def test_a_long_pull_request_title_is_shown_in_full(live_server: LiveServer, page: Page) -> None:
    open_page(page, live_server, PAGES["Board"], LAPTOP)

    expect(page.locator("[data-pr-card] h3").first).to_have_text(LONG_TITLE)


@pytest.mark.usefixtures("layout_site")
def test_an_unreadable_backup_folder_is_said_with_its_whole_unbroken_path(live_server: LiveServer, page: Page) -> None:
    open_page(page, live_server, PAGES["Health"], PHONE)

    expect(page.get_by_test_id("control-database-backup")).to_contain_text(
        re.compile(rf"TeaTree cannot read the backups \(.*{UNBROKEN}/backups.*\)")
    )


@pytest.mark.usefixtures("layout_site")
def test_the_walker_steps_through_the_findings_that_need_attention(live_server: LiveServer, page: Page) -> None:
    open_page(page, live_server, PAGES["Health"], LAPTOP)
    pager = page.locator("#findings [data-ui-walker]")
    position = pager.locator("[data-ui-walker-position]")
    attention = page.locator("#findings [data-ui-attention]")
    total = attention.count()

    expect(pager).to_be_visible()
    expect(position).to_contain_text(str(total))
    pager.get_by_role("button", name="Next").click()
    expect(attention.nth(0)).to_be_focused()
    expect(position).to_have_text(f"1 of {total}")
    pager.get_by_role("button", name="Next").click()
    expect(attention.nth(1)).to_be_focused()
    expect(position).to_have_text(f"2 of {total}")


@pytest.mark.usefixtures("layout_site")
def test_with_nothing_that_needs_attention_the_walker_is_hidden(live_server: LiveServer, page: Page) -> None:
    KnownIssue.objects.filter(severity__in=[KnownIssue.Severity.CRITICAL, KnownIssue.Severity.ERROR]).delete()
    a_worker_runs()
    open_page(page, live_server, PAGES["Health"], LAPTOP)

    expect(page.locator("#findings [data-ui-walker]")).to_be_hidden()


@pytest.mark.usefixtures("layout_site")
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_badge_carries_a_word_in_both_themes(live_server: LiveServer, page: Page, scheme: str) -> None:
    page.emulate_media(color_scheme=scheme)
    for name in ("Board lifecycle", "Health", "Loops", "Sessions", "Requests"):
        open_page(page, live_server, PAGES[name], LAPTOP)
        words = page.locator(".badge").evaluate_all("(badges) => badges.map((badge) => badge.textContent.trim())")

        require(f"{name} draws no badge", holds=bool(words))
        require(f"{name} in the {scheme} theme draws a badge with no word", holds=all(words))


def test_the_audit_reports_a_page_that_scrolls_sideways(page: Page) -> None:
    page.set_content('<main><p>ok</p><div style="width:2000px">wide</div></main>')

    require("a 2000px div raised no page-scroll finding", holds="page-scrolls-sideways" in LayoutAudit(page).kinds())


def test_the_audit_reports_a_box_wider_than_its_box_outside_a_scroll_container(page: Page) -> None:
    page.set_content(
        '<main><div style="width:100px"><span style="display:inline-block;width:300px">x</span></div></main>'
    )

    require("an overflowing box raised only other findings", holds=LayoutAudit(page).kinds() == {"overflow"})


def test_the_audit_reports_text_drawn_over_text(page: Page) -> None:
    page.set_content(
        '<main><div style="position:relative;height:40px">'
        '<span style="position:absolute;left:0;top:0">first label</span>'
        '<span style="position:absolute;left:10px;top:2px">second label</span></div></main>'
    )

    require("overlapping spans raised no overlap finding alone", holds=LayoutAudit(page).kinds() == {"overlap"})


def test_the_audit_reports_a_truncation_that_carries_no_title(page: Page) -> None:
    page.set_content('<main><p data-truncate>cut</p><p data-truncate title="cut in full">cut</p></main>')

    kinds = [finding.kind for finding in LayoutAudit(page).findings()]

    require(f"expected one untitled truncation, got {kinds}", holds=kinds == ["untitled-truncation"])


def test_the_audit_lets_a_wide_table_scroll_inside_its_own_container(page: Page) -> None:
    page.set_content(
        '<main><div data-scroll style="width:200px">'
        '<table style="width:900px"><tr><td>wide</td></tr></table></div></main>'
    )

    require("a table scrolling inside its container was reported", holds=LayoutAudit(page).findings() == [])
