"""The PR board, the ticket-FSM kanban board, and their htmx-poll partials."""

from dataclasses import replace
from typing import TYPE_CHECKING, TypedDict

from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET

from teatree.dash.cycle_time import build_merge_summary
from teatree.dash.pr_board import PrBoard, build_pr_board
from teatree.dash.selectors import BoardFilters, KanbanBoard, build_kanban_columns
from teatree.dash.views.base import nav_context
from teatree.dash.views.board_query import PAGE_PREFIX, board_filters, pager_urls, requested_pages, with_pager

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


class BoardContext(TypedDict):
    board: KanbanBoard
    filters: BoardFilters
    page_params: tuple[tuple[str, int], ...]


def _pr_board(request: "HttpRequest") -> PrBoard:
    board = build_pr_board(requested_pages(request))
    groups = tuple(
        replace(group, **pager_urls(request, "dash:board", group.key, group.page, has_next=group.has_next_page))
        for group in board.groups
    )
    return replace(board, groups=groups)


def _board_context(request: "HttpRequest") -> BoardContext:
    filters = board_filters(request)
    board = build_kanban_columns(filters)
    groups = tuple(
        replace(
            group,
            columns=tuple(with_pager(request, column, focused=bool(filters.focus_id)) for column in group.columns),
        )
        for group in board.groups
    )
    hidden = tuple(with_pager(request, column, focused=bool(filters.focus_id)) for column in board.hidden)
    paged = tuple(
        (f"{PAGE_PREFIX}{column.state}", column.page)
        for column in (*(column for group in groups for column in group.columns), *hidden)
        if column.page
    )
    return {"board": replace(board, groups=groups, hidden=hidden), "filters": filters, "page_params": paged}


@require_GET
def board(request: "HttpRequest") -> "HttpResponse":
    """Full board page — the open pull requests grouped by who acts next."""
    return render(
        request,
        "dash/board.html",
        {
            **nav_context("dash:board"),
            "pr_board": _pr_board(request),
            "prs_url": _columns_url(request, "dash:board_prs"),
            "merge_summary": build_merge_summary(),
        },
    )


@require_GET
def board_prs_partial(request: "HttpRequest") -> "HttpResponse":
    """Just the PR groups — the target of the PR board's htmx poll (no page chrome)."""
    return render(request, "dash/sections/pr_columns.html", {"pr_board": _pr_board(request)})


@require_GET
def board_lifecycle(request: "HttpRequest") -> "HttpResponse":
    """Full lifecycle page — the kanban of tickets grouped by ``Ticket.state``."""
    return render(
        request,
        "dash/board_lifecycle.html",
        {
            **nav_context("dash:board_lifecycle"),
            **_board_context(request),
            "columns_url": _columns_url(request, "dash:board_columns"),
        },
    )


def _columns_url(request: "HttpRequest", view: str) -> str:
    """The columns fragment for the same filters and pages, polled by the page."""
    return reverse(view, query=request.GET)


@require_GET
def board_columns_partial(request: "HttpRequest") -> "HttpResponse":
    """Just the columns fragment — the target of the htmx poll (no page chrome)."""
    return render(request, "dash/sections/lifecycle_columns.html", _board_context(request))
