"""Board flow order, ticket placement, filtering, and poll-swap stability.

The signature regression: a poll tick morphs the board in place without
resetting horizontal scroll or dropping the open side panel.
"""

import re

import pytest
from django.urls import reverse
from playwright.sync_api import Page, Request, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import BoardPage, ConfirmModal, DrawerPanel, PrBoardPage, SeededBoard, await_next_swap, require
from e2e.dash.seed import approved_ticket
from teatree.core.models.ticket import Ticket

State = Ticket.State

_SCROLL_TARGET = 240


@pytest.mark.usefixtures("seeded_board")
def test_rail_shows_the_four_groups_in_flow_order(live_server: LiveServer, page: Page) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    expect(board.group_titles).to_have_text(["Backlog", "Building", "Reviewing", "Landed"])


def test_seeded_tickets_land_in_their_state_columns(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    backlog_card = board.card_in_column(State.NOT_STARTED, seeded_board.backlog.pk)
    expect(backlog_card).to_be_hidden()
    board.expand_column(State.NOT_STARTED)
    expect(backlog_card).to_be_visible()
    expect(board.card_in_column(State.WORK_STARTED, seeded_board.building.pk)).to_be_visible()
    expect(board.card_in_column(State.REVIEW_REQUESTED, seeded_board.reviewing.pk)).to_be_visible()
    expect(board.card_in_column(State.MERGED, seeded_board.landed.pk)).to_be_visible()


def test_default_board_groups_the_open_pr_by_who_acts_next(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    pr = seeded_board.reviewing.pull_requests.get()
    board = PrBoardPage(page, live_server.url)
    board.open()
    expect(page.get_by_test_id("pr-group").locator(":scope > h3")).to_have_text(
        [
            re.compile(name)
            for name in ("Needs you", "Waiting on colleagues", "Factory working", "Ready to merge", "Blocked")
        ]
    )
    card = board.group("Blocked").locator(board.card(f"{pr.repo}!{pr.iid}"))
    expect(card).to_contain_text("could not be read")
    expect(card).to_contain_text("Approvals")
    expect(card).to_contain_text("Last activity")


def test_an_expanded_collapsed_column_stays_open_across_polls(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    backlog = board.column(State.NOT_STARTED).locator("details")
    expect(backlog).not_to_have_attribute("open", "")
    board.expand_column(State.NOT_STARTED)
    expect(backlog).to_have_attribute("open", "")
    expect(board.card_by_id(seeded_board.backlog.pk)).to_be_visible()

    await_next_swap(page)
    expect(backlog).to_have_attribute("open", "")


def test_text_filter_narrows_the_cards(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    board.search.fill("widget")
    board.search.press("Enter")
    expect(board.card_by_id(seeded_board.building.pk)).to_be_visible()
    expect(board.card_by_id(seeded_board.backlog.pk)).to_have_count(0)


def test_poll_preserves_board_scroll_and_open_drawer(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    page.set_viewport_size({"width": 700, "height": 800})
    board = BoardPage(page, live_server.url)
    board.open()
    # Open the side panel, then scroll the (wide, 13-column) board horizontally.
    drawer = board.open_drawer_for(seeded_board.reviewing.pk)
    expect(drawer.root).to_be_visible()
    settled = board.scroller.evaluate(f"el => (el.scrollLeft = {_SCROLL_TARGET}, el.scrollLeft)")
    require("the board did not scroll, so there is no position for the morph to preserve", holds=settled > 0)

    await_next_swap(page)
    scroll = board.scroller.evaluate("el => el.scrollLeft")
    require(f"board scroll reset to {scroll}, expected {settled} (morph must preserve it)", holds=scroll == settled)
    expect(drawer.root).to_be_visible()


def test_review_now_on_a_card_enqueues_without_opening_the_drawer_first(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    testable = approved_ticket(state=State.TESTED, short_description="ready for review")
    board = BoardPage(page, live_server.url)
    board.open()
    expect(board.enqueue_buttons_on(seeded_board.reviewing.pk)).to_have_count(0)
    review_now = board.enqueue_buttons_on(testable.pk).filter(has_text="Review now")
    expect(review_now).to_be_enabled()

    drawer = DrawerPanel(page)
    expect(drawer.root).to_be_hidden()
    action_url = live_server.url + reverse("dash:task_action", args=[testable.pk])
    drawer_url = live_server.url + reverse("dash:ticket_drawer", args=[testable.pk])
    requests: list[Request] = []

    def record_request(request: Request) -> None:
        requests.append(request)

    page.on("request", record_request)

    review_now.click()
    with page.expect_response(action_url) as action:
        ConfirmModal(page).accept()

    require(f"Review now returned HTTP {action.value.status}", holds=action.value.ok)
    expect(drawer.root).to_be_visible()
    expect(drawer.task_blocks).to_contain_text("reviewing")
    task = testable.tasks.get(phase="reviewing")
    expect(drawer.task_blocks).to_contain_text(f"TODO-{task.pk}")
    ticket_requests = [(request.method, request.url) for request in requests if request.url in {action_url, drawer_url}]
    require(f"Review now sent {ticket_requests!r}", holds=ticket_requests == [("POST", action_url)])
