"""Page objects + support types for the /dash/ e2e lane.

Locators are the dashboard's ``data-test`` ids (the suite's test id attribute), narrowed by the
object's own data attribute where one page shows many; ac-ui's own parts are reached through their
documented ``data-ui-*`` hooks. Web-first ``expect`` assertions live in the specs; these objects only
locate. Kept out of ``conftest.py`` so the specs import them
once (no conftest double-import).
"""

from dataclasses import dataclass, field
from http import HTTPStatus

from playwright.sync_api import ConsoleMessage, Locator, Page, Request, Response

from e2e.dash.layout_audit import LayoutAudit
from teatree.core.models.ticket import Ticket


def require(claim: str, *, holds: bool) -> None:
    if not holds:
        raise AssertionError(claim)


def await_next_swap(page: Page) -> None:
    """Block until the next htmx swap on the page has settled (a poll tick, a form post)."""
    page.evaluate(
        "() => { window.__dashSettled = false;"
        " document.addEventListener('htmx:afterSettle', () => { window.__dashSettled = true; }, { once: true }); }"
    )
    page.wait_for_function("() => window.__dashSettled === true")


@dataclass(frozen=True, slots=True)
class SeededBoard:
    backlog: Ticket
    building: Ticket
    reviewing: Ticket
    landed: Ticket


@dataclass
class ConsoleGuard:
    errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    bad_responses: list[str] = field(default_factory=list)

    def on_console(self, message: ConsoleMessage) -> None:
        if message.type == "error":
            self.errors.append(message.text)

    def on_page_error(self, error: object) -> None:
        self.errors.append(str(error))

    def on_request_failed(self, request: Request) -> None:
        self.failed_requests.append(request.url)

    def on_response(self, response: Response) -> None:
        # A 404 for a static asset (missing font/css/js) is an HTTP response, not a
        # request failure, so it must be caught here. Redirects (3xx) are fine.
        if response.status >= HTTPStatus.BAD_REQUEST:
            self.bad_responses.append(f"{response.status} {response.url}")

    @property
    def is_clean(self) -> bool:
        return not (self.errors or self.failed_requests or self.bad_responses)

    @property
    def report(self) -> str:
        return f"console errors={self.errors} failed={self.failed_requests} bad_responses={self.bad_responses}"

    def raise_if_dirty(self) -> None:
        if not self.is_clean:
            raise AssertionError(self.report)


@dataclass(frozen=True, slots=True)
class ConfirmModal:
    """ac-ui's confirmation dialog, which asks before a guarded button posts."""

    page: Page

    @property
    def root(self) -> Locator:
        return self.page.get_by_role("alertdialog")

    @property
    def question(self) -> Locator:
        return self.root.locator("h2")

    def accept(self) -> None:
        self.root.locator('button[value="ok"]').click()

    def dismiss(self) -> None:
        self.root.locator('button[value="cancel"]').click()


@dataclass(frozen=True, slots=True)
class BoardPage:
    page: Page
    base_url: str

    def open(self) -> Response | None:
        return self.page.goto(f"{self.base_url}/dash/board/lifecycle/")

    @property
    def group_titles(self) -> Locator:
        return self.page.locator("section.ac-board-group > h3")

    @property
    def scroller(self) -> Locator:
        return self.page.locator(".ac-board")

    @property
    def search(self) -> Locator:
        return self.page.get_by_test_id("board-filter-text")

    @property
    def columns(self) -> Locator:
        return self.page.get_by_test_id("board-column")

    def column(self, state: str) -> Locator:
        return self.columns.and_(self.page.locator(f'[data-state="{state}"]'))

    def expand_column(self, state: str) -> None:
        self.column(state).locator("summary").click()

    @property
    def cards(self) -> Locator:
        return self.page.get_by_test_id("ticket-card")

    def card_by_id(self, ticket_id: int) -> Locator:
        return self.cards.and_(self.page.locator(f'[data-ticket="{ticket_id}"]'))

    def card_in_column(self, state: str, ticket_id: int) -> Locator:
        return self.column(state).get_by_test_id("ticket-card").and_(self.page.locator(f'[data-ticket="{ticket_id}"]'))

    def failure_chip_on(self, ticket_id: int) -> Locator:
        return self.card_by_id(ticket_id).get_by_test_id("failure-chip")

    def enqueue_buttons_on(self, ticket_id: int) -> Locator:
        return self.card_by_id(ticket_id).get_by_test_id("enqueue-button")

    def open_drawer_for(self, ticket_id: int) -> "DrawerPanel":
        self.card_by_id(ticket_id).locator("h3").click()
        return DrawerPanel(self.page)


@dataclass(frozen=True, slots=True)
class LabelBox:
    text: str
    width: float
    longest_word_width: float
    lines: int

    @property
    def is_readable(self) -> bool:
        return self.lines == 1 and self.width >= self.longest_word_width


_MEASURE_LABELS = """async (card) => {
  await document.fonts.ready;
  return [...card.querySelectorAll('dt')].map((dt) => {
    const words = dt.textContent.trim().split(/\\s+/);
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;white-space:nowrap';
    probe.style.font = getComputedStyle(dt).font;
    probe.textContent = words.reduce((longest, word) => (word.length > longest.length ? word : longest));
    document.body.appendChild(probe);
    const longest_word_width = probe.getBoundingClientRect().width;
    probe.remove();
    const range = document.createRange();
    range.selectNodeContents(dt);
    const lineTops = new Set([...range.getClientRects()].map((rect) => Math.round(rect.top)));
    const width = dt.getBoundingClientRect().width;
    return { text: dt.textContent.trim(), width, longest_word_width, lines: lineTops.size };
  });
}"""


def _label_boxes(card: Locator) -> list[LabelBox]:
    return [LabelBox(**measured) for measured in card.evaluate(_MEASURE_LABELS)]


@dataclass(frozen=True, slots=True)
class CycleTimePage:
    page: Page
    base_url: str

    def open(self) -> Response | None:
        return self.page.goto(f"{self.base_url}/dash/cycle-time/")

    @property
    def merge_cards(self) -> Locator:
        return self.page.get_by_test_id("merge-card")

    @property
    def merge_list(self) -> Locator:
        return self.page.locator("#merge-waits ul.dash-list")

    def raise_if_labels_squeezed(self) -> None:
        for details in self.merge_cards.locator("summary").all():
            details.click()
        squeezed = [box for card in self.merge_cards.all() for box in _label_boxes(card) if not box.is_readable]
        if squeezed:
            msg = f"labels squeezed: {squeezed}"
            raise AssertionError(msg)

    def raise_if_page_scrolls_sideways(self) -> None:
        overflow = LayoutAudit(self.page).page_overflow()
        if overflow > 0:
            msg = f"the page overflows by {overflow}px"
            raise AssertionError(msg)

    def raise_if_merge_section_scrolls_sideways(self) -> None:
        overflow = LayoutAudit.overflow_of(self.page.locator("#merge-waits"))
        if overflow > 0:
            msg = f"the merge section overflows by {overflow}px"
            raise AssertionError(msg)


@dataclass(frozen=True, slots=True)
class LoopItem:
    """One loop's row, which is a fold: its head says what it is, and its forms open on demand."""

    page: Page
    name: str

    @property
    def root(self) -> Locator:
        return self.page.get_by_test_id("loop-row").and_(self.page.locator(f'[data-loop="{self.name}"]'))

    @property
    def interval(self) -> Locator:
        return self.root.get_by_test_id("cadence-interval")

    def change_interval(self) -> Locator:
        self.root.locator("summary").first.click()
        self.root.get_by_text("Change interval", exact=True).click()
        return self.interval


@dataclass(frozen=True, slots=True)
class PrBoardPage:
    page: Page
    base_url: str

    def open(self) -> Response | None:
        return self.page.goto(f"{self.base_url}/dash/board/")

    def group(self, name: str) -> Locator:
        return self.page.get_by_test_id("pr-group").and_(self.page.locator(f'[data-pr-group="{name}"]'))

    def card(self, ref: str) -> Locator:
        return self.page.get_by_test_id("pr-card").and_(self.page.locator(f'[data-pr-card="{ref}"]'))


@dataclass(frozen=True, slots=True)
class DrawerPanel:
    page: Page

    @property
    def panel(self) -> Locator:
        return self.page.get_by_test_id("ticket-panel")

    @property
    def root(self) -> Locator:
        return self.panel.get_by_test_id("ticket-detail")

    @property
    def close_button(self) -> Locator:
        return self.panel.locator('form[method="dialog"]:not(.modal-backdrop) button')

    @property
    def transition_buttons(self) -> Locator:
        return self.root.get_by_test_id("transition-button")

    @property
    def enqueue_buttons(self) -> Locator:
        return self.root.get_by_test_id("enqueue-button")

    @property
    def mermaid_svg(self) -> Locator:
        return self.root.locator("[data-ui-diagram] svg")

    @property
    def attempt_errors(self) -> Locator:
        return self.root.get_by_test_id("attempt-error")

    @property
    def history_rows(self) -> Locator:
        return self.root.get_by_test_id("transition-row")

    @property
    def task_blocks(self) -> Locator:
        return self.root.get_by_test_id("task-block")

    @property
    def pr_chips(self) -> Locator:
        return self.root.get_by_test_id("pr-chip")
