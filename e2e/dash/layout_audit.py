"""What a reader would see break on the page now open, measured by ac-ui's layout audit, plus the gutters."""

from dataclasses import dataclass

from ac_ui.testing import LayoutFinding, layout_audit
from playwright.sync_api import Locator, Page

_PAGE_OVERFLOW = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"

_GUTTERS = """async () => {
  await document.fonts.ready;
  const main = document.querySelector('main');
  const box = main.getBoundingClientRect();
  const style = getComputedStyle(main);
  const viewport = document.documentElement.clientWidth;
  return [box.left + parseFloat(style.paddingLeft), viewport - box.right + parseFloat(style.paddingRight)];
}"""

_WIDEST_PARAGRAPH_PAST_THE_MEASURE = """async () => {
  await document.fonts.ready;
  let worst = 0;
  for (const paragraph of document.querySelectorAll('main p')) {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;width:75ch';
    probe.style.font = getComputedStyle(paragraph).font;
    paragraph.appendChild(probe);
    worst = Math.max(worst, paragraph.getBoundingClientRect().width - probe.getBoundingClientRect().width);
    probe.remove();
  }
  return worst;
}"""

_OVERFLOW_OF = """(el) => Math.max(
  el.scrollWidth - el.clientWidth,
  el.getBoundingClientRect().right - document.documentElement.clientWidth,
)"""

MIN_SIDE_GUTTER = 16


@dataclass(frozen=True, slots=True)
class LayoutAudit:
    """The audit of one page, or of what sits under ``scope`` (the drawer is audited alone: it covers the board)."""

    page: Page
    scope: str = "body"

    def findings(self) -> list[LayoutFinding]:
        return layout_audit(self.page, self.scope)

    def kinds(self) -> set[str]:
        return {finding.kind for finding in self.findings()}

    def raise_if_broken(self, where: str) -> None:
        if found := self.findings():
            lines = "\n".join(f"  {finding.kind}: {finding.detail}" for finding in found)
            msg = f"{where} breaks its layout:\n{lines}"
            raise AssertionError(msg)

    def page_overflow(self) -> float:
        return self.page.evaluate(_PAGE_OVERFLOW)

    def raise_if_the_gutters_are_narrow(self, where: str) -> None:
        left, right = self.page.evaluate(_GUTTERS)
        if min(left, right) < MIN_SIDE_GUTTER:
            msg = f"{where}: side gutters are {left}px and {right}px, under {MIN_SIDE_GUTTER}px"
            raise AssertionError(msg)

    def raise_if_a_paragraph_passes_the_measure(self, where: str) -> None:
        past = self.page.evaluate(_WIDEST_PARAGRAPH_PAST_THE_MEASURE)
        if past > 1:
            msg = f"{where}: a paragraph is {past}px wider than 75ch"
            raise AssertionError(msg)

    @staticmethod
    def overflow_of(element: Locator) -> float:
        return element.evaluate(_OVERFLOW_OF)

    @staticmethod
    def height_of(element: Locator) -> float:
        return element.evaluate("(el) => el.getBoundingClientRect().height")
