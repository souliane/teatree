"""The inbox in a browser: a question answered with one press, and the chat that keeps what is being written."""

import re

import pytest
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from e2e.dash.pom import await_next_swap
from e2e.dash.showcase import seed_showcase

PHONE = {"width": 375, "height": 812}
_ASKED = "What is still open for the spring release?"


@pytest.fixture
def showcase(request: pytest.FixtureRequest) -> None:
    request.getfixturevalue("transactional_db")
    seed_showcase()


@pytest.mark.usefixtures("showcase")
def test_a_question_says_what_each_answer_does_and_one_press_answers_it(live_server: LiveServer, page: Page) -> None:
    page.goto(f"{live_server.url}/dash/inbox/")
    expect(page.get_by_role("heading", level=1)).to_have_text("2 questions need your answer")
    question = page.get_by_role("article", name="Should guests see the delivery date before they give an address?")
    expect(question).to_contain_text("The date depends on the country")
    expect(question).to_contain_text("Nine of ten orders go to Austria.")
    expect(question).to_contain_text("Recommended. Guests see a date at once")

    question.get_by_role("button", name="Show it for Austria").click()

    expect(page.get_by_role("heading", level=1)).to_have_text("1 question needs your answer")
    expect(question).to_have_count(0)


@pytest.mark.usefixtures("showcase")
def test_a_conversation_opens_beside_the_list_with_its_links_and_newest_message_in_view(
    live_server: LiveServer, page: Page
) -> None:
    page.goto(f"{live_server.url}/dash/inbox/")
    chat = page.locator("#conversations")
    chat.get_by_role("link", name=_ASKED).click()

    expect(chat.get_by_role("heading", name=_ASKED)).to_be_visible()
    expect(chat.get_by_role("link", name="Voucher codes", exact=True)).to_be_visible()
    expect(chat.get_by_role("log").locator("li").last).to_be_in_viewport()
    expect(page).to_have_url(re.compile(r"/dash/inbox/\?thread="))


@pytest.mark.usefixtures("showcase")
def test_a_sent_message_appears_and_a_poll_keeps_the_next_one_being_written(
    live_server: LiveServer, page: Page
) -> None:
    page.goto(f"{live_server.url}/dash/inbox/?thread=new")
    chat, words = page.locator("#conversations"), page.get_by_label("Your message")
    words.fill("Please look at the voucher codes")
    words.press("Enter")

    expect(chat.get_by_role("log")).to_contain_text("Please look at the voucher codes")
    expect(chat.get_by_role("log")).to_contain_text("The coordinator has your message.")
    expect(words).to_have_value("")

    words.fill("and one more")
    await_next_swap(page)
    expect(words).to_have_value("and one more")


@pytest.mark.usefixtures("showcase")
def test_a_phone_shows_the_list_or_the_open_conversation_and_the_places_at_the_bottom(
    live_server: LiveServer, page: Page
) -> None:
    page.set_viewport_size(PHONE)
    page.goto(f"{live_server.url}/dash/inbox/")
    listed, words = page.get_by_role("list", name="Conversations"), page.get_by_label("Your message")
    expect(page.locator("nav.ac-dock").get_by_role("link")).to_have_count(5)
    expect(words).to_be_hidden()

    listed.get_by_role("link", name=_ASKED).click()
    expect(words).to_be_visible()
    expect(listed).to_be_hidden()

    page.get_by_role("link", name="Back", exact=True).click()
    expect(listed).to_be_visible()
    expect(words).to_be_hidden()
