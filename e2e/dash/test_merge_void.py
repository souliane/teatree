"""A voided merge leaves the Landed column, and the drawer shows the void without losing the merge history.

The rows are written by the real path: ``reconcile_merged`` on a keystone audit, then
``plan_void`` + ``apply_void`` as a human answering yes at a terminal (forge stubbed).
"""

import re

import pytest
from playwright.sync_api import Locator, Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import BoardPage, DrawerPanel
from teatree.core.models.ticket import Ticket
from teatree.dash.selectors import COLUMN_GROUPS
from tests.void_merge_fixtures import landed_ticket, void_pr

State = Ticket.State
CHIP = "example-org/example-repo!41 · Merge voided"
_CHIP_TEXT = re.compile(rf"{re.escape(CHIP)}$")


@pytest.fixture
def voided_ticket(request: pytest.FixtureRequest) -> Ticket:
    request.getfixturevalue("transactional_db")
    ticket = landed_ticket()
    void_pr()
    ticket.refresh_from_db()
    return ticket


def _history(page: Page) -> Locator:
    return DrawerPanel(page).history_rows


def test_a_voided_ticket_leaves_the_landed_column(live_server: LiveServer, page: Page, voided_ticket: Ticket) -> None:
    board = BoardPage(page, live_server.url)
    board.open()

    expect(board.card_in_column(State.CODED, voided_ticket.pk)).to_be_visible()
    for state in dict(COLUMN_GROUPS)["Landed"]:
        expect(board.card_in_column(state, voided_ticket.pk)).to_have_count(0)
    expect(board.card_by_id(voided_ticket.pk).get_by_test_id("pr-chip")).to_have_text(_CHIP_TEXT)


def test_the_drawer_shows_the_void_and_keeps_the_merge_history(
    live_server: LiveServer, page: Page, voided_ticket: Ticket
) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(voided_ticket.pk)

    expect(_history(page).last).to_contain_text(State.CODED.label)
    expect(_history(page).last.locator("[title]").first).to_have_attribute("title", f"From: {State.MERGED.label}")
    expect(_history(page).last).to_contain_text("void_merge")
    merge_entry = _history(page).filter(has_text="reconcile_merged")
    expect(merge_entry).to_have_count(1)
    expect(merge_entry).to_contain_text(State.MERGED.label)
    expect(merge_entry.locator("[title]").first).to_have_attribute("title", f"From: {State.CODED.label}")
    expect(drawer.pr_chips).to_have_text(_CHIP_TEXT)
    expect(drawer.transition_buttons.filter(has_text=re.compile(r"^\s*void_merge\s*$"))).to_have_count(0)
