"""What a board request asks for: its filters and pages, and the links to the page before and after."""

from dataclasses import replace
from typing import TYPE_CHECKING, TypedDict

from django.urls import reverse

from teatree.core.models.ticket import Ticket
from teatree.dash.selectors import BoardFilters, KanbanColumn

if TYPE_CHECKING:
    from django.http import HttpRequest

PAGE_PREFIX = "page_"
_COLLAPSED_STATES = (Ticket.State.NOT_STARTED, Ticket.State.DELIVERED)
_TRUTHY = {"1", "true", "on"}


def _page_number(raw: str) -> int:
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def requested_pages(request: "HttpRequest") -> dict[str, int]:
    return {
        key.removeprefix(PAGE_PREFIX): _page_number(value)
        for key, value in request.GET.items()
        if key.startswith(PAGE_PREFIX)
    }


def board_filters(request: "HttpRequest") -> BoardFilters:
    focus_id = _page_number(request.GET.get("focus", ""))
    return BoardFilters(
        role=request.GET.get("role", "").strip(),
        kind=request.GET.get("kind", "").strip(),
        text=request.GET.get("text", "").strip(),
        include_ignored=request.GET.get("ignored") in _TRUTHY or bool(focus_id),
        focus_id=focus_id,
        pages=requested_pages(request),
    )


class _PagerUrls(TypedDict):
    next_url: str
    prev_url: str


def pager_urls(request: "HttpRequest", page_view: str, key: str, page: int, *, has_next: bool) -> _PagerUrls:
    def url(target: int) -> str:
        params = request.GET.copy()
        params[f"{PAGE_PREFIX}{key}"] = str(target)
        return f"{reverse(page_view)}?{params.urlencode()}"

    return {"next_url": url(page + 1) if has_next else "", "prev_url": url(page - 1) if page else ""}


def with_pager(request: "HttpRequest", column: KanbanColumn, *, focused: bool) -> KanbanColumn:
    return replace(
        column,
        **pager_urls(request, "dash:board_lifecycle", column.state, column.page, has_next=column.has_next_page),
        collapsed=column.state in _COLLAPSED_STATES and not focused,
    )
