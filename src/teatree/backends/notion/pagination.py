"""Read a Notion list until its declared end or the caller's row limit."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

import httpx

from teatree.backends.notion.errors import NotionError, NotionIncompleteEnumerationError
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class ReadWindow:
    rows: list[RawAPIDict]
    complete: bool


def _page(response: httpx.Response, target: str) -> tuple[list[RawAPIDict], str | None]:
    try:
        body = response.json()
    except ValueError as exc:
        msg = f"Incomplete Notion read of {target}: invalid JSON."
        raise NotionIncompleteEnumerationError(msg) from exc
    rows = body.get("results") if isinstance(body, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        msg = f"Incomplete Notion read of {target}: expected a results list of objects."
        raise NotionIncompleteEnumerationError(msg)
    more = body.get("has_more")
    cursor = body.get("next_cursor")
    if not isinstance(more, bool) or (more and not (isinstance(cursor, str) and cursor.strip())):
        msg = f"Incomplete Notion read of {target}: missing or invalid pagination information."
        raise NotionIncompleteEnumerationError(msg)
    return cast("list[RawAPIDict]", rows), cursor if more else None


def read_window(fetch: Callable[[str | None], httpx.Response], *, target: str, limit: int) -> ReadWindow:
    if limit < 0:
        msg = "The Notion row limit must be zero or positive."
        raise NotionError(msg)
    rows: list[RawAPIDict] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page, cursor = _page(fetch(cursor), target)
        rows.extend(page)
        if cursor in seen:
            msg = f"Incomplete Notion read of {target}: the pagination cursor repeated, so the walk is not advancing."
            raise NotionIncompleteEnumerationError(msg)
        if limit and len(rows) >= limit:
            return ReadWindow(rows[:limit], complete=len(rows) == limit and cursor is None)
        if cursor is None:
            return ReadWindow(rows, complete=True)
        seen.add(cursor)
