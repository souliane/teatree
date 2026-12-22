"""The right side panel: open, legal transitions, round trip, and dismissal.

Card-click opens it, only legal FSM transitions render, executing one moves the
card, history rows show, and Esc / the close button dismiss it.
"""

import pytest
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import BoardPage, ConfirmModal, SeededBoard, await_next_swap, require
from e2e.dash.seed import approved_ticket
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_transition_labels import TICKET_TRANSITION_LABELS

State = Ticket.State
_NEXT_POLL_MS = 10_000
_SCOPE = TICKET_TRANSITION_LABELS["scope"]


def test_card_click_opens_the_side_panel(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(seeded_board.building.pk)
    expect(drawer.root).to_be_visible()
    expect(drawer.root).to_contain_text("build the widget")


def test_only_legal_transitions_render(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    board.expand_column(State.NOT_STARTED)
    drawer = board.open_drawer_for(seeded_board.backlog.pk)
    # `scope` is a legal move from NOT_STARTED; `deliver`/`ship` belong to far later
    # states and must never be offered here (exact-name match — `merge` would collide
    # with the legal `reconcile_merged`).
    expect(drawer.transition_buttons.filter(has_text=_SCOPE)).to_have_count(1)
    offered = {text.strip() for text in drawer.transition_buttons.all_inner_texts()}
    far_later = {TICKET_TRANSITION_LABELS["mark_delivered"], TICKET_TRANSITION_LABELS["ship"]}
    require(f"far-later transitions offered: {offered}", holds=not far_later & offered)


def test_confirming_the_transition_moves_the_card(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    board.expand_column(State.NOT_STARTED)
    drawer = board.open_drawer_for(seeded_board.backlog.pk)
    drawer.transition_buttons.filter(has_text=_SCOPE).click()
    confirm = ConfirmModal(page)
    expect(confirm.question).to_have_text(f"{_SCOPE} #{seeded_board.backlog.ticket_number}?")
    confirm.accept()

    expect(board.card_in_column(State.SCOPED, seeded_board.backlog.pk)).to_be_visible(timeout=_NEXT_POLL_MS)
    expect(board.card_in_column(State.NOT_STARTED, seeded_board.backlog.pk)).to_have_count(0)


def test_dismissing_the_transition_confirm_keeps_the_card(
    live_server: LiveServer, page: Page, seeded_board: SeededBoard
) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    board.expand_column(State.NOT_STARTED)
    drawer = board.open_drawer_for(seeded_board.backlog.pk)
    drawer.transition_buttons.filter(has_text=_SCOPE).click()
    confirm = ConfirmModal(page)
    expect(confirm.question).to_have_text(f"{_SCOPE} #{seeded_board.backlog.ticket_number}?")
    confirm.dismiss()
    expect(confirm.root).to_have_count(0)
    await_next_swap(page)

    expect(board.card_in_column(State.NOT_STARTED, seeded_board.backlog.pk)).to_be_visible()
    expect(board.card_in_column(State.SCOPED, seeded_board.backlog.pk)).to_have_count(0)


def test_transition_history_rows_render(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(seeded_board.reviewing.pk)
    expect(drawer.root.locator("#ticket-history-title")).to_contain_text("How it got here")
    expect(drawer.history_rows.filter(has=page.locator('[class*="ac-hue-"]'))).not_to_have_count(0)


def test_escape_closes_the_panel(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(seeded_board.building.pk)
    expect(drawer.root).to_be_visible()
    page.keyboard.press("Escape")
    expect(drawer.panel).not_to_be_visible()
    expect(drawer.root).to_have_count(0)


def test_close_button_closes_the_panel(live_server: LiveServer, page: Page, seeded_board: SeededBoard) -> None:
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(seeded_board.building.pk)
    expect(drawer.root).to_be_visible()
    drawer.close_button.click()
    expect(drawer.panel).not_to_be_visible()
    expect(drawer.root).to_have_count(0)


@pytest.mark.usefixtures("seeded_board")
def test_review_now_enqueues_a_task_and_disables_its_own_button(live_server: LiveServer, page: Page) -> None:
    """Prioritising a PR is a click — and a second click cannot duplicate it."""
    testable = approved_ticket(state=Ticket.State.TESTED, short_description="ready for review")
    board = BoardPage(page, live_server.url)
    board.open()
    drawer = board.open_drawer_for(testable.pk)
    review_now = drawer.enqueue_buttons.filter(has_text="Review now")
    expect(review_now).to_be_enabled()

    review_now.click()
    ConfirmModal(page).accept()

    # The drawer swaps in place carrying the queued task, and the button that queued
    # it is now disabled — the refusal is shown rather than left to be discovered.
    expect(drawer.task_blocks).to_contain_text("reviewing")
    expect(drawer.enqueue_buttons.filter(has_text="Review now")).to_be_disabled()
    expect(drawer.enqueue_buttons.filter(has_text="Ship now")).to_have_count(0)
