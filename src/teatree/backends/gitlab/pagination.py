"""Cross-check GitLab offset pagination before treating a listing as authoritative."""

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    import httpx


def _count(raw: str | None, name: str, previous: int | None = None) -> int | None:
    if raw is None:
        return previous
    if not raw.isascii() or not raw.isdecimal() or (previous is not None and int(raw) != previous):
        msg = f"Inconsistent GitLab pagination header {name}"
        raise ValueError(msg)
    return int(raw)


def _linked_page(links: dict[str | None, dict[str, str]], rel: str) -> int | None:
    if rel not in links:
        return None
    pages = parse_qs(urlsplit(links[rel]["url"]).query, keep_blank_values=True).get("page", [])
    page = _count(pages[0], f"{rel} link") if len(pages) == 1 else None
    if not page:
        msg = f"Invalid GitLab pagination {rel} link"
        raise ValueError(msg)
    return page


@dataclass(slots=True)
class PageTotals:
    pages: int | None = None
    items: int | None = None

    def verify(self, response: "httpx.Response", *, page: int, received: int, next_page: int | None) -> None:
        headers = response.headers
        links = response.links if headers.get("link") else {}
        last_page = _linked_page(links, "last")
        self.pages = _count(headers.get("x-total-pages"), "x-total-pages", self.pages)
        if last_page is not None:
            if self.pages is not None and last_page != max(1, self.pages):
                msg = "GitLab pagination total pages disagree with the last link"
                raise ValueError(msg)
            if self.pages is None:
                self.pages = last_page
        self.items = _count(headers.get("x-total"), "x-total", self.items)
        _count(headers.get("x-page"), "x-page", page)
        if self.pages is not None and (
            (self.pages == 0 and received != 0)
            or page > max(1, self.pages)
            or (next_page is not None) != (page < self.pages)
        ):
            msg = "GitLab pagination cursor disagrees with total pages"
            raise ValueError(msg)
        if self.items is not None and (received > self.items or (next_page is None and received != self.items)):
            msg = "GitLab pagination item count disagrees with the listing"
            raise ValueError(msg)
        linked_next = _linked_page(links, "next")
        if linked_next is not None and linked_next != next_page:
            msg = "GitLab pagination cursor disagrees with the next link"
            raise ValueError(msg)
        if next_page is None and "x-next-page" not in headers and self.pages is None and self.items is None:
            msg = "GitLab pagination end is unconfirmed"
            raise ValueError(msg)
